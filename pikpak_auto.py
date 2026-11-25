#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RSS 自动追番 -> PikPak 云下载

流程:拉取 RSS(蜜柑 MyBangumi / 单番 RSS / DMHY 等) -> 找出未处理的新条目
     -> 取磁链(条目自带磁链则直接用;否则下载 .torrent 计算 infohash 生成磁链)
     -> 调用官方 PikPak CLI `pikpak task add` 建云下载任务
     -> 把已处理条目写入 seen.json 去重(由 GitHub Actions 回写仓库)
     -> 每轮结束清理「本脚本自建任务」的已完成/已失败记录(只删记录不删文件)

环境变量:
  PIKPAK_TOKEN        PikPak PAT(必填,官方 CLI 通过此环境变量认证)
  RSS_URL             RSS 订阅链接(必填)
  PIKPAK_FOLDER_ID    目标文件夹 ID(可选,优先于文件夹名)
  PIKPAK_FOLDER_NAME  目标文件夹名(可选,脚本会在网盘根目录按名查找)
  MAX_NEW_PER_RUN     单次运行最多新建任务数,默认 10(防首次配置错误时刷屏)
  ADD_LATEST_ON_FIRST_RUN  首次运行(无 seen.json)时是否顺带把最新一集存入,默认 1;
                           其余已有条目只登记为已处理,不会补存旧集
  DRY_RUN             =1 时只打印将要执行的动作,不真正建任务(本地/手动测试用)
  CLEAN_TASK_HISTORY  每轮结束清理本脚本自建任务的已完成/已失败记录,默认开;
                      设为 0 关闭。清理范围严格限定为脚本自己登记在 seen.json
                      里的任务 ID——手动添加或他人添加的记录绝不会被删。
  RENAME_CLOUD        建完任务后等待其完成,把目标文件夹里新增的文件在云端
                      标准化改名(去字幕组标签、补 SxxEyy、剧名季度标记转季号),
                      默认开;设为 0 关闭。改名只改名称不改文件 ID,不影响去重
                      与任务记录清理;解析不出的文件名保持原样。
  RENAME_WAIT_SEC     等待本轮任务完成的最长秒数,默认 480;超时的任务跳过
                      改名(文件保留原名,本地下载时仍会按标准名归档)。

仅使用 Python 标准库,无第三方依赖。
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

RSS_URL = os.environ.get("RSS_URL", "").strip()
FOLDER_ID = os.environ.get("PIKPAK_FOLDER_ID", "").strip()
FOLDER_NAME = os.environ.get("PIKPAK_FOLDER_NAME", "").strip()
STATE_PATH = os.environ.get("STATE_PATH", "seen.json")
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN", "10") or "10")
ADD_LATEST_FIRST = os.environ.get("ADD_LATEST_ON_FIRST_RUN", "1") != "0"
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
CLEAN_HISTORY = (os.environ.get("CLEAN_TASK_HISTORY", "1").strip() or "1") != "0"
RENAME_CLOUD = os.environ.get("RENAME_CLOUD", "1").strip() != "0"
RENAME_WAIT_SEC = int(os.environ.get("RENAME_WAIT_SEC", "480") or "480")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) pikpak-auto-rss/1.0"

MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[^\"'\s<>]+", re.I)


def log(msg):
    print(msg, flush=True)


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# ---------------- bencode / torrent -> magnet ----------------

def _bdecode(data, i):
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1:j + 1 + n], j + 1 + n
    raise ValueError("invalid bencode at %d" % i)


def torrent_infohash(data):
    """返回种子 info 字典的 SHA1(btih,十六进制小写)。"""
    if data[0:1] != b"d":
        raise ValueError("not a torrent file")
    i = 1
    while data[i:i + 1] != b"e":
        key, i = _bdecode(data, i)
        start = i
        _, i = _bdecode(data, i)
        if key == b"info":
            return hashlib.sha1(data[start:i]).hexdigest()
    raise ValueError("info dict not found")


# ---------------- RSS ----------------

def fetch_items():
    raw = http_get(RSS_URL)
    root = ET.fromstring(raw)
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or link or title).strip()
        desc = it.findtext("description") or ""
        enc = it.find("enclosure")
        enc_url = (enc.get("url") or "").strip() if enc is not None else ""
        magnet = ""
        m = MAGNET_RE.search(desc) or MAGNET_RE.search(link)
        if m:
            magnet = m.group(0).rstrip(".,;)")
        items.append({
            "title": title,
            "link": link,
            "guid": guid,
            "enclosure": enc_url,
            "magnet": magnet,
        })
    return items


def item_magnet(item):
    """返回 (infohash_or_key, magnet)。优先用条目自带磁链,否则下载种子转换。"""
    if item["magnet"]:
        m = re.search(r"btih:([A-Za-z0-9]+)", item["magnet"])
        key = ("btih:" + m.group(1).lower()) if m else item["guid"]
        return key, item["magnet"]
    if item["enclosure"]:
        tb = http_get(item["enclosure"])
        ih = torrent_infohash(tb)
        magnet = "magnet:?xt=urn:btih:%s&dn=%s" % (
            ih, urllib.parse.quote(item["title"]))
        return "btih:" + ih, magnet
    raise ValueError("条目既无磁链也无种子链接: %s" % item["title"])


# ---------------- PikPak CLI ----------------

def run_cli(args):
    return subprocess.run(["pikpak"] + args, capture_output=True, text=True)


def check_auth():
    r = run_cli(["auth", "status", "-F", "json"])
    if r.returncode != 0:
        raise RuntimeError("PikPak 认证失败,请检查 PIKPAK_TOKEN 是否正确/已过期:\n"
                           + (r.stderr or r.stdout))
    log("PikPak 认证 OK")


def _walk_dicts(node, out):
    if isinstance(node, dict):
        out.append(node)
        for v in node.values():
            _walk_dicts(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_dicts(v, out)


def resolve_folder_id():
    if FOLDER_ID:
        return FOLDER_ID
    if not FOLDER_NAME:
        return ""
    r = run_cli(["ls", "--type", "folder", "-l", "200", "-F", "json"])
    if r.returncode != 0:
        raise RuntimeError("列目录失败:\n" + (r.stderr or r.stdout))
    try:
        data = json.loads(r.stdout)
    except Exception:
        raise RuntimeError("无法解析 pikpak ls 输出:\n" + r.stdout[:500])
    dicts = []
    _walk_dicts(data, dicts)
    names = []
    for d in dicts:
        name = d.get("name") or d.get("file_name")
        fid = d.get("id") or d.get("file_id")
        if name and fid:
            names.append(name)
            if name == FOLDER_NAME:
                log("目标文件夹: %s (id=%s)" % (name, fid))
                return fid
    raise RuntimeError("根目录下找不到文件夹「%s」。现有文件夹: %s"
                       % (FOLDER_NAME, ", ".join(names) or "(无)"))


def _parse_task_id(text):
    """从 task add 的 JSON 输出里提取任务 ID;提取不到返回空串(该任务不纳入清理)。"""
    try:
        data = json.loads(text)
    except Exception:
        return ""
    dicts = []
    _walk_dicts(data, dicts)
    for d in dicts:
        if d.get("task_id"):
            return str(d["task_id"])
    for d in dicts:
        if d.get("id") and (d.get("file_name") or d.get("name")):
            return str(d["id"])
    return ""


def add_task(magnet, parent_id):
    """建云下载任务,返回任务 ID(可能为空串)。"""
    args = ["task", "add", magnet, "-F", "json"]
    if parent_id:
        args += ["-p", parent_id]
    if DRY_RUN:
        log("[DRY_RUN] pikpak " + " ".join(args))
        return ""
    r = run_cli(args)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return _parse_task_id(r.stdout)


def _task_phase(d):
    for k in ("phase", "status", "state"):
        v = d.get(k)
        if isinstance(v, str) and v:
            return v.lower()
    return ""


def _list_task_ids(phases, want):
    """按状态分组列出任务,返回 {task_id: phase}。want 为 phase 关键词元组,
    返回结果会按任务自带的状态字段再核一遍(字段缺失时以筛选结果为准)。"""
    found = {}
    token = ""
    for _ in range(10):  # 最多 10 页 x 100 条,防异常情况下无限翻页
        args = ["task", "ls", "-s", phases, "-l", "100", "-F", "json"]
        if token:
            args += ["--token", token]
        r = run_cli(args)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip())
        data = json.loads(r.stdout)
        tasks = data.get("tasks") if isinstance(data, dict) else data
        if not isinstance(tasks, list):
            tasks = []
        for t in tasks:
            if not isinstance(t, dict):
                continue
            tid = t.get("id") or t.get("task_id")
            if not tid:
                continue
            phase = _task_phase(t)
            if phase and not any(s in phase for s in want):
                continue  # 状态对不上筛选意图,跳过(宁可少删,不可误删)
            found[str(tid)] = phase
        token = data.get("next_page_token") if isinstance(data, dict) else ""
        if not token:
            break
    return found


def cleanup_task_history(tracked_ids):
    """只清理 tracked_ids(本脚本自建并登记的任务)中已完成/已失败的记录。

    只删记录,绝不删文件(task rm 不带 --delete-files)。
    返回 (删除条数, 仍在进行中因而保留登记的任务 ID 列表)。
    登记中但在任务列表里已不存在的 ID 视为记录已被移除,静默丢弃。
    """
    if not tracked_ids:
        return 0, []
    done = _list_task_ids("complete,error", ("complete", "error", "fail"))
    active = _list_task_ids("pending,running", ("pending", "running"))
    targets = [tid for tid in tracked_ids if tid in done]
    for i in range(0, len(targets), 50):
        chunk = targets[i:i + 50]
        rr = run_cli(["task", "rm"] + chunk)
        if rr.returncode != 0:
            raise RuntimeError((rr.stderr or rr.stdout).strip())
    remaining = [tid for tid in tracked_ids if tid in active]
    return len(targets), remaining


# ---------------- 云端标准化改名 ----------------

_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _strip_season_marker(series, explicit_season):
    """处理剧名自带的季度标记(第N季 / Season N):标记从剧名中去掉;
    返回 (剧名, 季号)——季号仅在文件名没有显式 Sxx 时采用,否则为 None。"""
    season = None
    m = re.search(r"\bSeason\s*(\d{1,2})\b", series, re.I)
    if m:
        season = int(m.group(1))
        series = (series[:m.start()] + series[m.end():]).strip()
    m = re.search(r"第([0-9一二三四五六七八九十]+)季", series)
    if m:
        tok = m.group(1)
        n = int(tok) if tok.isdigit() else _CN_DIGITS.get(tok)
        if n:
            season = n
            series = (series[:m.start()] + series[m.end():]).strip()
    series = re.sub(r"\s+", " ", series).strip()
    return series, (None if explicit_season else season)


def standardize_name(name):
    """把字幕组文件名标准化为「剧名 - SxxEyy<其余标签>.ext」:
    去掉开头的 [字幕组] 标签与剧名里的季度标记;只有集号时补 S01。
    已是标准形或解析不出时返回 None(不改名)。本地同步脚本用同一套规则。"""
    base, dot, ext = name.rpartition(".")
    if not dot or not ext or len(ext) > 5:
        return None
    season = None
    m = re.match(r"^(?:\[[^\]]*\]\s*)?(.+?)\s+-\s+S(\d{1,2})E(\d{1,3})(.*)$",
                 base, re.I)
    if m:
        series, season, ep, rest = (m.group(1), int(m.group(2)),
                                    int(m.group(3)), m.group(4))
        explicit = True
    else:
        m = re.match(r"^(?:\[[^\]]*\]\s*)?(.+?)\s+-\s+(\d{1,4})((?:\s|_|\[).*)?$",
                     base)
        if not m:
            return None
        series, ep, rest = m.group(1), int(m.group(2)), (m.group(3) or "")
        if 1900 <= ep <= 2099:
            return None  # 更像年份(如电影名 - 2024),不当集号处理
        explicit = False
    series, marker_season = _strip_season_marker(series, explicit)
    if season is None:
        season = marker_season or 1
    if not series:
        return None
    new = "%s - S%02dE%02d%s.%s" % (series, season, ep, rest, ext)
    return new if new != name else None


def _list_folder(folder_id):
    """列出文件夹全部条目,返回 {id: name}。"""
    out = {}
    token = ""
    for _ in range(10):
        args = ["ls", folder_id, "-l", "200", "-F", "json"]
        if token:
            args += ["-t", token]
        r = run_cli(args)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip())
        data = json.loads(r.stdout)
        files = data.get("files") if isinstance(data, dict) else data
        if not isinstance(files, list):
            files = []
        for f in files:
            if not isinstance(f, dict):
                continue
            fid = f.get("id") or f.get("file_id")
            name = f.get("name") or f.get("file_name")
            if fid and name:
                out[str(fid)] = str(name)
        token = data.get("next_page_token") if isinstance(data, dict) else ""
        if not token:
            break
    return out


def wait_and_rename(task_ids, folder_id, before_ids):
    """等本轮新建的任务全部结束,把目标文件夹里新增的文件标准化改名。

    新增文件 = 完成后文件夹里 ID 不在 before_ids 中的条目;改名只改名称。
    超时未完成的任务,其文件尚未出现,自然不会被改到,保留原名。
    """
    deadline = time.time() + RENAME_WAIT_SEC
    pending = list(task_ids)
    while pending and time.time() < deadline:
        active = _list_task_ids("pending,running", ("pending", "running"))
        pending = [t for t in pending if t in active]
        if pending:
            time.sleep(30)
    if pending:
        log("等待任务完成超时(%d 个未结束),已完成部分照常改名" % len(pending))
    after = _list_folder(folder_id)
    renamed = 0
    for fid, name in after.items():
        if fid in before_ids:
            continue
        new = standardize_name(name)
        if not new:
            continue
        r = run_cli(["rename", fid, new, "-F", "json"])
        if r.returncode == 0:
            renamed += 1
            log("云端改名: %s -> %s" % (name, new))
        else:
            log("云端改名失败(保留原名): %s (%s)"
                % (name, (r.stderr or r.stdout).strip()[:200]))
    if renamed:
        log("云端改名完成: %d 个" % renamed)


# ---------------- state ----------------

def load_state():
    """返回 (seen_set, tracked_task_ids);状态文件不存在时返回 None。"""
    if not os.path.exists(STATE_PATH):
        return None
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return set(data.get("seen", [])), list(data.get("tasks", []))


def save_state(seen, tasks):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"seen": sorted(seen)[-2000:], "tasks": list(tasks)[-500:]},
                  f, ensure_ascii=False, indent=1)


# ---------------- main ----------------

def main():
    if not RSS_URL:
        log("缺少环境变量 RSS_URL")
        return 1
    if not os.environ.get("PIKPAK_TOKEN") and not DRY_RUN:
        log("缺少环境变量 PIKPAK_TOKEN")
        return 1
    if not DRY_RUN:
        check_auth()
    parent_id = resolve_folder_id() if not DRY_RUN else (FOLDER_ID or "")

    items = fetch_items()
    if not items:
        log("RSS 没有条目,结束")
        return 0
    log("RSS 条目数: %d" % len(items))

    state = load_state()
    first_run = state is None
    if first_run:
        seen, pending_tasks = set(), []
        log("首次运行:登记现有条目为已处理(不补存旧集)")
    else:
        seen, pending_tasks = state

    # 以 guid 为主键去重;处理顺序从旧到新
    new_items = [it for it in items if it["guid"] not in seen]
    if first_run and ADD_LATEST_FIRST and new_items:
        to_add = new_items[:1]          # 只顺带存最新一集
        for it in new_items[1:]:
            seen.add(it["guid"])
    elif first_run:
        to_add = []
        for it in new_items:
            seen.add(it["guid"])
    else:
        to_add = list(reversed(new_items))
    if len(to_add) > MAX_NEW:
        log("新条目 %d 个,超过单次上限 %d,本次只处理最早的 %d 个,其余下次继续"
            % (len(to_add), MAX_NEW, MAX_NEW))
        overflow = to_add[MAX_NEW:]
        to_add = to_add[:MAX_NEW]
    else:
        overflow = []

    before_ids = None
    if RENAME_CLOUD and not DRY_RUN and parent_id:
        try:
            before_ids = set(_list_folder(parent_id).keys())
        except Exception as e:
            log("改名准备失败(本轮跳过云端改名): %s" % e)
    new_tids = []
    added, failed = 0, 0
    for it in to_add:
        try:
            key, magnet = item_magnet(it)
            if key in seen:
                seen.add(it["guid"])
                continue
            tid = add_task(magnet, parent_id)
            if tid:
                pending_tasks.append(tid)
                new_tids.append(tid)
            seen.add(it["guid"])
            seen.add(key)
            added += 1
            log("已建任务: %s" % it["title"])
            save_state(seen, pending_tasks)
            time.sleep(2)
        except Exception as e:
            failed += 1
            log("失败(下次重试): %s -> %s" % (it["title"], e))
    for it in overflow:
        pass  # 留待下次运行处理,不登记
    save_state(seen, pending_tasks)
    log("完成:新建 %d,失败 %d" % (added, failed))
    if RENAME_CLOUD and not DRY_RUN and before_ids is not None and new_tids:
        try:
            wait_and_rename(new_tids, parent_id, before_ids)
        except Exception as e:
            log("云端改名步骤异常(不影响追番): %s" % e)
    if CLEAN_HISTORY and not DRY_RUN:
        try:
            n, remaining = cleanup_task_history(pending_tasks)
            if remaining != pending_tasks:
                pending_tasks = remaining
                save_state(seen, pending_tasks)
            if n:
                log("已清理自建任务记录: %d 条(只删记录,文件保留)" % n)
            else:
                log("自建任务记录无需清理")
        except Exception as e:
            log("清理任务记录失败(不影响追番,下次重试): %s" % e)
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
