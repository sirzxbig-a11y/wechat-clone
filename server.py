#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信双开重签工具 · 本地网页面板

在本机起一个 HTTP 服务，浏览器打开后点按钮即可重签微信 / 创建多开 / 删除副本。
只监听 127.0.0.1，不对外网暴露；实际重签动作复用同目录（或上一级）的 resign-wechat.sh。
"""

import glob
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(BASE_DIR, "index.html")

# resign-wechat.sh：优先同目录，其次上一级目录
SCRIPT_CANDIDATES = [
    os.path.join(BASE_DIR, "resign-wechat.sh"),
    os.path.join(os.path.dirname(BASE_DIR), "resign-wechat.sh"),
]
SCRIPT = next((p for p in SCRIPT_CANDIDATES if os.path.isfile(p)), SCRIPT_CANDIDATES[0])

MAIN_BUNDLE = "com.tencent.xinWeChat"
WORK_BUNDLE = "com.mywork.wechat"
CLONE_PREFIX = "com.mywork.wechat"
CLONE_RE = re.compile(r"^com\.mywork\.wechat\d+$")
META_PATH = os.path.expanduser("~/Library/Application Support/WeChatResign/clones.json")

MAIN_APP = "/Applications/WeChat.app"
WORK_APP = "/Applications/工作微信.app"


def run(cmd, timeout=600):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", "执行超时"
    except Exception as e:
        return 1, "", str(e)


def plist_get(app, key):
    code, out, _ = run(["/usr/libexec/PlistBuddy", "-c", "Print :" + key,
                        os.path.join(app, "Contents", "Info.plist")], timeout=20)
    return out.strip() if (code == 0 and out.strip()) else None


def sig_kind(app):
    code, out, err = run(["codesign", "-dv", app], timeout=20)
    text = (out or "") + (err or "")
    if "Authority=Apple Mac OS Application Signing" in text:
        return "appstore"
    if "Signature=adhoc" in text:
        return "adhoc"
    return "unknown"


def link_target(path):
    if os.path.islink(path):
        try:
            return os.readlink(path)
        except Exception:
            return None
    if os.path.isdir(path):
        return "(真实目录)"
    return None


def data_for(bid):
    """返回某个 bundle id 的聊天数据目录信息。"""
    base = os.path.expanduser("~/Library/Containers/%s/Data/Documents" % bid)
    files = os.path.join(base, "xwechat_files")
    if os.path.islink(files):
        return {"path": files, "target": link_target(files), "kind": "xwechat_files"}
    if os.path.isdir(files):
        if os.path.islink(base):
            return {"path": files, "target": link_target(base), "kind": "Documents"}
        return {"path": files, "target": "(真实目录)", "kind": "xwechat_files"}
    if os.path.islink(base):
        return {"path": base, "target": link_target(base), "kind": "Documents"}
    return {"path": files, "target": None, "kind": "xwechat_files"}


def data_root_for(bid):
    """解析某个实例真正的 xwechat_files 数据根目录（穿透软链接）。"""
    doc = os.path.expanduser("~/Library/Containers/%s/Data/Documents" % bid)
    if os.path.islink(doc):
        base = os.readlink(doc)
    else:
        base = doc
    return os.path.realpath(os.path.join(base, "xwechat_files"))


def is_wechat_instance(bid):
    return bid == MAIN_BUNDLE or bid.startswith(CLONE_PREFIX)


def instance_label(bid, app):
    if bid == MAIN_BUNDLE:
        return "主微信"
    if bid == WORK_BUNDLE:
        return "工作微信"
    name = os.path.basename(app)
    return name[:-4] if name.endswith(".app") else name


def instance_info(app):
    bid = plist_get(app, "CFBundleIdentifier") or ""
    return {
        "app": app,
        "path": app,
        "name": instance_label(bid, app),
        "label": instance_label(bid, app),
        "bundle_id": bid,
        "version": plist_get(app, "CFBundleShortVersionString"),
        "signature": sig_kind(app),
        "data": data_for(bid),
    }


def app_status(app):
    if not os.path.isdir(app):
        return {"exists": False, "path": app, "backup": bool(glob.glob(app + ".orig*"))}
    return {
        "exists": True,
        "path": app,
        "bundle_id": plist_get(app, "CFBundleIdentifier"),
        "version": plist_get(app, "CFBundleShortVersionString"),
        "signature": sig_kind(app),
        "backup": bool(glob.glob(app + ".orig*")),
    }


def list_instances():
    items = []
    for d in glob.glob("/Applications/*.app"):
        bid = plist_get(d, "CFBundleIdentifier") or ""
        if is_wechat_instance(bid):
            items.append(instance_info(d))
    items.sort(key=lambda x: (0 if x["bundle_id"] == MAIN_BUNDLE else 1 if x["bundle_id"] == WORK_BUNDLE else 2,
                              x["name"]))
    return items


def list_clones():
    return [i for i in list_instances()
            if i["bundle_id"].startswith(CLONE_PREFIX) and i["bundle_id"] != WORK_BUNDLE]


def _load_clone_meta():
    try:
        with open(META_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_clone_meta(meta):
    try:
        os.makedirs(os.path.dirname(META_PATH), exist_ok=True)
        with open(META_PATH, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _remember_name(bid, name):
    meta = _load_clone_meta()
    meta[bid] = name
    _save_clone_meta(meta)


def _forget_name(bid):
    meta = _load_clone_meta()
    if bid in meta:
        meta.pop(bid, None)
        _save_clone_meta(meta)


def is_clone_bundle(bid):
    return bool(CLONE_RE.match(bid or ""))


def list_orphans(meta=None):
    """找出应用本体不存在、但容器/聊天数据还残留的工作微信或多开副本。"""
    if meta is None:
        meta = _load_clone_meta()
    installed = set()
    for d in glob.glob("/Applications/*.app"):
        bid = plist_get(d, "CFBundleIdentifier")
        if bid:
            installed.add(bid)
    items = []
    base = os.path.expanduser("~/Library/Containers")
    for p in glob.glob(os.path.join(base, "com.mywork.wechat*")):
        bid = os.path.basename(p)
        if not (bid == WORK_BUNDLE or is_clone_bundle(bid)):
            continue
        if bid in installed:
            continue
        doc = os.path.join(p, "Data", "Documents")
        has_data = os.path.isdir(os.path.join(doc, "app_data")) or os.path.lexists(os.path.join(doc, "xwechat_files"))
        if not has_data:
            continue
        label = meta.get(bid) or ("工作微信" if bid == WORK_BUNDLE
                                  else "微信副本" + bid.replace(CLONE_PREFIX, ""))
        items.append({"bundle_id": bid, "label": label, "container": p,
                      "data": data_for(bid), "missing_app": True})
    items.sort(key=lambda x: x["bundle_id"])
    return items


def next_bundle_id():
    existing = set()
    for d in glob.glob("/Applications/*.app"):
        bid = plist_get(d, "CFBundleIdentifier")
        if bid:
            existing.add(bid)
    i = 2
    while True:
        bid = "%s%d" % (CLONE_PREFIX, i)
        if bid not in existing:
            return bid
        i += 1


def get_status():
    instances = list_instances()
    meta = _load_clone_meta()
    changed = False
    for i in instances:
        if is_clone_bundle(i["bundle_id"]) and meta.get(i["bundle_id"]) != i["label"]:
            meta[i["bundle_id"]] = i["label"]
            changed = True
    if changed:
        _save_clone_meta(meta)
    clones = [i for i in instances
              if i["bundle_id"].startswith(CLONE_PREFIX) and i["bundle_id"] != WORK_BUNDLE]
    return {
        "script": SCRIPT if os.path.isfile(SCRIPT) else None,
        "instances": instances,
        "clones": clones,
        "orphans": list_orphans(meta),
        "main": app_status(MAIN_APP),
        "work": app_status(WORK_APP),
    }


def resign(mode):
    if not os.path.isfile(SCRIPT):
        return {"ok": False, "output": "找不到 resign-wechat.sh，请把它放到本工具目录或上一级目录。"}
    code, out, err = run(["bash", SCRIPT, mode], timeout=900)
    output = out + ("\n" + err if err.strip() else "")
    return {"ok": code == 0, "code": code, "output": output.strip()}


def update_clone(bundle_id):
    """用最新的主微信更新一个多开副本：保留原 bundle id / 应用名，重签，不碰聊天数据。"""
    bid = (bundle_id or "").strip()
    if not bid.startswith(CLONE_PREFIX) or bid == WORK_BUNDLE:
        return {"ok": False, "output": "只能更新多开副本（不能更新主微信 / 工作微信）：%s" % bid}
    if not os.path.isdir(MAIN_APP):
        return {"ok": False, "output": "找不到主微信：%s" % MAIN_APP}

    target = None
    for d in glob.glob("/Applications/*.app"):
        if plist_get(d, "CFBundleIdentifier") == bid:
            target = d
            break
    if not target:
        return {"ok": False, "output": "找不到副本：%s" % bid}
    if target == MAIN_APP or target == WORK_APP:
        return {"ok": False, "output": "目标不是多开副本：%s" % target}

    run(["pkill", "-TERM", "-f", target], timeout=15)
    time.sleep(1)
    run(["pkill", "-KILL", "-f", target], timeout=15)

    work = tempfile.mkdtemp(prefix="wechat-clone-update-")
    tmp_app = os.path.join(work, os.path.basename(target))
    try:
        code, out, err = run(["ditto", MAIN_APP, tmp_app], timeout=300)
        if code != 0:
            return {"ok": False, "output": "复制主微信失败：%s%s" % (out, err)}
        run(["chmod", "-R", "u+w", tmp_app], timeout=120)

        code, out, err = run(["/usr/libexec/PlistBuddy", "-c",
                              "Set :CFBundleIdentifier %s" % bid,
                              os.path.join(tmp_app, "Contents", "Info.plist")], timeout=30)
        if code != 0:
            return {"ok": False, "output": "设置 bundle id 失败：%s%s" % (out, err)}

        ent = os.path.join(work, "empty.plist")
        with open(ent, "w") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0"><dict/></plist>\n')

        code, out, err = run(["codesign", "--force", "--deep", "--sign", "-",
                              "--entitlements", ent, tmp_app], timeout=600)
        if code != 0:
            return {"ok": False, "output": "重签名失败：%s%s" % (out, err)}

        code, out, err = run(["codesign", "--verify", "--deep", "--strict", tmp_app], timeout=120)
        if code != 0:
            return {"ok": False, "output": "签名校验失败：%s%s" % (out, err)}

        bak = target + ".orig"
        if os.path.exists(bak):
            stamp = bak + "." + time.strftime("%Y%m%d-%H%M%S")
            run(["mv", bak, stamp], timeout=60)
        code, out, err = run(["mv", target, bak], timeout=60)
        if code != 0:
            return {"ok": False, "output": "备份旧副本失败：%s%s" % (out, err)}
        code, out, err = run(["mv", tmp_app, target], timeout=60)
        if code != 0:
            run(["mv", bak, target], timeout=60)
            return {"ok": False, "output": "替换副本失败：%s%s" % (out, err)}

        ver = plist_get(target, "CFBundleShortVersionString") or "?"
        return {"ok": True,
                "output": "已更新并重签：%s (bundle: %s | v%s)\n原版已备份：%s"
                          % (target, bid, ver, bak)}
    finally:
        run(["rm", "-rf", work], timeout=60)


def update_all_clones():
    """用最新的主微信更新并重签所有多开副本。"""
    clones = list_clones()
    if not clones:
        return {"ok": True, "code": 0, "output": "没有多开副本需要更新。"}
    outputs = []
    ok = True
    for c in clones:
        r = update_clone(c["bundle_id"])
        outputs.append(r.get("output", ""))
        if not r.get("ok"):
            ok = False
    return {"ok": ok, "code": 0 if ok else 1, "output": "\n".join(o for o in outputs if o)}


def resign_all():
    """重签主微信 + 工作微信，然后用更新后的主微信更新所有多开副本。"""
    base = resign("both")
    output = base.get("output", "")
    if not base.get("ok"):
        return {"ok": False, "code": base.get("code", 1),
                "output": (output + "\n主微信/工作微信重签失败，已中止副本更新。").strip()}
    res = update_all_clones()
    combined = (output + "\n" + res.get("output", "")).strip()
    return {"ok": bool(res.get("ok")), "code": res.get("code", 0), "output": combined}


WECHAT_APP_ID = "836500024"
WECHAT_LOOKUP_URL = "https://itunes.apple.com/lookup?id=%s&entity=macSoftware&country=cn" % WECHAT_APP_ID


def _version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0"))


def fetch_latest_wechat():
    req = urllib.request.Request(WECHAT_LOOKUP_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    for r in data.get("results", []):
        if r.get("bundleId") == MAIN_BUNDLE or str(r.get("trackId")) == WECHAT_APP_ID:
            return r.get("version"), r.get("trackViewUrl") or "https://apps.apple.com/cn/app/id%s" % WECHAT_APP_ID
    raise RuntimeError("App Store 查询结果为空")


def update_all_to_latest(stage):
    """检查 App Store 最新版；需要时引导更新主微信，然后重签并同步所有实例。"""
    current = plist_get(MAIN_APP, "CFBundleShortVersionString") or "?"
    stage("正在查询 App Store 上的微信最新版本（当前主微信 v%s）..." % current)
    try:
        latest, view_url = fetch_latest_wechat()
    except Exception as e:
        return {"ok": False, "output": "查询 App Store 最新版本失败：%s\n你可以稍后再试，或先点「一键重签全部」。" % e}
    stage("当前主微信 v%s，App Store 最新版 v%s" % (current, latest))
    need_update = _version_tuple(current) < _version_tuple(latest)
    if need_update:
        inst = find_instance(MAIN_BUNDLE)
        if inst:
            stage("发现新版本 v%s，正在退出主微信..." % latest)
            _quit_instances([inst])
        mas = None
        for p in ("/opt/homebrew/bin/mas", "/usr/local/bin/mas", shutil.which("mas") or ""):
            if p and os.path.isfile(p) and os.access(p, os.X_OK):
                mas = p
                break
        if mas:
            stage("发现新版本 v%s，正在通过 mas 请求 App Store 更新..." % latest)
            code, out, err = run([mas, "upgrade", WECHAT_APP_ID], timeout=300)
            if code != 0:
                stage("mas 更新失败：%s\n改用打开 App Store 更新页面..." % ((err or out).strip()[:200]))
                mas = None
        if not mas:
            stage("发现新版本 v%s，正在打开 App Store 更新页面，请在 App Store 点击更新微信..." % latest)
            run(["open", "macappstore://showUpdatesPage"], timeout=30)
        start = time.time()
        deadline = start + 600
        last_notice = 0
        updated = False
        while time.time() < deadline:
            time.sleep(3)
            cur = plist_get(MAIN_APP, "CFBundleShortVersionString") or "?"
            if _version_tuple(cur) >= _version_tuple(latest):
                updated = True
                break
            waited = int(time.time() - start)
            if waited - last_notice >= 15:
                last_notice = waited
                stage("等待 App Store 完成更新（当前 v%s，目标 v%s）...\n请在 App Store 页面点击「更新」微信；已等待 %d 秒（最多 600 秒）"
                      % (cur, latest, waited))
        if not updated:
            return {"ok": False, "output": "等待 App Store 更新超时（当前 v%s，最新 v%s）。\n请在 App Store 中完成微信更新后，再点击一次「更新全部到最新版」或「一键重签全部」。"
                                          % (plist_get(MAIN_APP, "CFBundleShortVersionString") or "?", latest)}
        time.sleep(2)
        stage("主微信已更新到 v%s，正在重签主微信并同步工作微信和所有多开副本..." % latest)
    else:
        stage("主微信已是最新版本 v%s，正在重签并同步所有微信副本..." % current)
    res = resign_all()
    final_ver = plist_get(MAIN_APP, "CFBundleShortVersionString") or current
    head = "版本检查：当前主微信 v%s，App Store 最新版 v%s\n" % (final_ver, latest)
    return {"ok": res.get("ok"), "code": res.get("code", 0), "output": (head + res.get("output", "")).strip()}


def rollback(which):
    app = MAIN_APP if which == "main" else WORK_APP
    orig = app + ".orig"
    if not os.path.isdir(orig):
        return {"ok": False, "output": "找不到备份：%s" % orig}
    run(["pkill", "-TERM", "-f", app], timeout=15)
    time.sleep(2)
    run(["pkill", "-KILL", "-f", app], timeout=15)
    if os.path.isdir(app):
        aside = "%s.rollback-%s" % (app, time.strftime("%Y%m%d-%H%M%S"))
        code, out, err = run(["mv", app, aside], timeout=60)
        if code != 0:
            return {"ok": False, "output": "移走当前应用失败：%s%s" % (out, err)}
    code, out, err = run(["mv", orig, app], timeout=60)
    if code != 0:
        return {"ok": False, "output": "恢复备份失败：%s%s" % (out, err)}
    return {"ok": True, "output": "已回滚：%s" % app}


def apply_data_source(bid, data_from):
    """把新副本的 xwechat_files 软链接到某个已有实例的数据根目录（不复制）。"""
    src_root = data_root_for(data_from)
    if not os.path.isdir(src_root):
        return "源数据目录不存在（按全新数据处理）：%s" % src_root

    dest_doc = os.path.expanduser("~/Library/Containers/%s/Data/Documents" % bid)
    os.makedirs(dest_doc, exist_ok=True)
    link = os.path.join(dest_doc, "xwechat_files")
    if os.path.lexists(link):
        try:
            os.unlink(link)
        except Exception:
            pass
    os.symlink(src_root, link)
    return "已沿用已有数据（软链接）：%s" % src_root


def create_clone(name, bundle_id=None, data_from=None):
    """从主微信复制一个副本、改 bundle id、ad-hoc 重签，得到一个新的多开微信。"""
    name = (name or "").strip()
    if not name:
        return {"ok": False, "output": "请输入副本名称（如：微信3）"}
    if "/" in name or ":" in name or name.startswith("."):
        return {"ok": False, "output": "副本名称不能包含 / : 或以 . 开头"}
    target = "/Applications/%s.app" % name
    if os.path.exists(target):
        return {"ok": False, "output": "已存在同名应用：%s" % target}
    if not os.path.isdir(MAIN_APP):
        return {"ok": False, "output": "找不到主微信：%s" % MAIN_APP}

    bid = (bundle_id or "").strip() or next_bundle_id()

    work = tempfile.mkdtemp(prefix="wechat-clone-")
    tmp_app = os.path.join(work, "%s.app" % name)
    try:
        code, out, err = run(["ditto", MAIN_APP, tmp_app], timeout=300)
        if code != 0:
            return {"ok": False, "output": "复制失败：%s%s" % (out, err)}
        run(["chmod", "-R", "u+w", tmp_app], timeout=120)

        code, out, err = run(["/usr/libexec/PlistBuddy", "-c",
                              "Set :CFBundleIdentifier %s" % bid,
                              os.path.join(tmp_app, "Contents", "Info.plist")], timeout=30)
        if code != 0:
            return {"ok": False, "output": "设置 bundle id 失败：%s%s" % (out, err)}

        ent = os.path.join(work, "empty.plist")
        with open(ent, "w") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0"><dict/></plist>\n')

        code, out, err = run(["codesign", "--force", "--deep", "--sign", "-",
                              "--entitlements", ent, tmp_app], timeout=600)
        if code != 0:
            return {"ok": False, "output": "重签名失败：%s%s" % (out, err)}

        code, out, err = run(["codesign", "--verify", "--deep", "--strict", tmp_app], timeout=120)
        if code != 0:
            return {"ok": False, "output": "签名校验失败：%s%s" % (out, err)}

        code, out, err = run(["mv", tmp_app, target], timeout=120)
        if code != 0:
            return {"ok": False, "output": "安装失败：%s%s" % (out, err)}

        notes = []
        if data_from:
            try:
                notes.append(apply_data_source(bid, data_from))
            except Exception as e:
                notes.append("沿用数据设置失败：%s" % e)

        msg = "已创建多开微信：%s\nbundle id: %s" % (target, bid)
        if notes:
            msg += "\n" + "\n".join(notes)
        msg += "\n到「应用程序」双击打开，登录你要开的账号即可。"
        _remember_name(bid, name)
        return {"ok": True, "app": target, "bundle_id": bid, "output": msg}
    finally:
        run(["rm", "-rf", work], timeout=60)


def delete_clone(bundle_id):
    """删除一个多开副本：同时清除它的独立聊天数据。"""
    bid = (bundle_id or "").strip()
    if not bid.startswith(CLONE_PREFIX) or bid == WORK_BUNDLE:
        return {"ok": False, "output": "只能删除多开副本（不能删主微信 / 工作微信）"}

    target = None
    for d in glob.glob("/Applications/*.app"):
        if plist_get(d, "CFBundleIdentifier") == bid:
            target = d
            break
    if not target:
        return {"ok": False, "output": "找不到该副本：%s" % bid}

    run(["pkill", "-TERM", "-f", target], timeout=15)
    time.sleep(1)
    run(["pkill", "-KILL", "-f", target], timeout=15)

    code, out, err = run(["rm", "-rf", target], timeout=120)
    if code != 0:
        return {"ok": False, "output": "删除应用失败：%s%s" % (out, err)}

    # 清理该副本的历史 .orig 备份
    for bak in glob.glob(target + ".orig*"):
        run(["rm", "-rf", bak], timeout=120)

    container = os.path.expanduser("~/Library/Containers/%s" % bid)
    data_note = "（未发现独立数据）"
    data_dir = os.path.join(container, "Data")
    if os.path.isdir(data_dir):
        code, out, err = run(["rm", "-rf", data_dir], timeout=120)
        if code == 0:
            data_note = "（已清除独立聊天数据）"
        else:
            data_note = "（应用已删除；聊天数据部分未能清除，可忽略）"

    _forget_name(bid)
    return {"ok": True, "output": "已删除副本：%s\n%s" % (target, data_note)}


def rebuild_missing(bundle_id, name=None):
    """应用本体丢失但数据容器还在时，用当前主微信按原 bundle id 重建应用本体。"""
    bid = (bundle_id or "").strip()
    if not (bid == WORK_BUNDLE or is_clone_bundle(bid)):
        return {"ok": False, "output": "只能重建工作微信或多开副本：%s" % bid}
    for inst in list_instances():
        if inst["bundle_id"] == bid:
            return {"ok": False, "output": "该实例的应用本体已经存在，无需重建：%s" % inst["path"]}
    container = os.path.expanduser("~/Library/Containers/%s" % bid)
    if not os.path.isdir(container):
        return {"ok": False, "output": "找不到该实例的数据容器：%s" % container}
    meta = _load_clone_meta()
    if bid == WORK_BUNDLE:
        target_name = "工作微信"
    else:
        target_name = (name or meta.get(bid) or ("微信副本" + bid.replace(CLONE_PREFIX, ""))).strip()
    r = create_clone(target_name, bundle_id=bid, data_from=None)
    if r.get("ok"):
        r["output"] = ("已重建缺失的实例：%s\nbundle id: %s\n原聊天数据容器已保留并继续使用，数据软链接未改动。\n%s"
                       % (r.get("app"), bid, r.get("output", "")))
    return r


def open_app(app):
    if not (app.startswith("/Applications/") and app.endswith(".app") and os.path.isdir(app)):
        return {"ok": False, "output": "非法应用路径"}
    run(["open", app], timeout=30)
    return {"ok": True, "output": "已打开：%s" % app}


JOBS = {}
JOBS_LOCK = threading.Lock()


def find_instance(bid):
    for inst in list_instances():
        if inst["bundle_id"] == bid:
            return inst
    return None


def _expand_path(p):
    return os.path.abspath(os.path.expanduser((p or "").strip()))


def _safe_name(name):
    return "".join(c for c in (name or "WeChat") if c not in '/\\:*?"<>|\n\r\t') or "WeChat"


def _is_inside(child, parent):
    try:
        c, p = os.path.realpath(child), os.path.realpath(parent)
        return os.path.commonpath([c, p]) == p
    except Exception:
        return False


def _instances_sharing_root(bid):
    root = data_root_for(bid)
    group = [i for i in list_instances() if data_root_for(i["bundle_id"]) == root]
    return root, group


def _source_data_root(path):
    """接受“包含 xwechat_files 的文件夹”或 xwechat_files 目录本身。"""
    p = _expand_path(path)
    if not p or not os.path.isdir(p):
        return None
    cand = os.path.join(p, "xwechat_files")
    if os.path.isdir(cand):
        return os.path.realpath(cand)
    if os.path.basename(os.path.normpath(p)) == "xwechat_files":
        return os.path.realpath(p)
    try:
        names = os.listdir(p)
    except Exception:
        names = []
    if any(n == "all_users" or n.startswith("wxid_") for n in names):
        return os.path.realpath(p)
    return None


def _check_space(src_root, dest_parent):
    code, out, _ = run(["du", "-sk", src_root], timeout=180)
    if code != 0:
        return
    try:
        need_kb = int(out.split()[0])
    except Exception:
        return
    free = shutil.disk_usage(dest_parent).free
    if free < need_kb * 1024 + 100 * 1024 * 1024:
        raise RuntimeError("目标磁盘空间不足：需要约 %.1f GB，可用约 %.1f GB"
                           % (need_kb / 1048576.0, free / 1073741824.0))


def _quit_instances(instances):
    names = []
    for inst in instances:
        names.append(inst["label"])
        run(["pkill", "-TERM", "-f", inst["path"]], timeout=15)
    time.sleep(2)
    for inst in instances:
        run(["pkill", "-KILL", "-f", inst["path"]], timeout=15)
    return names


def _switch_group_links(group, new_root):
    notes = []
    stamp = time.strftime("%Y%m%d_%H%M%S")
    for inst in group:
        bid = inst["bundle_id"]
        link = os.path.expanduser("~/Library/Containers/%s/Data/Documents/xwechat_files" % bid)
        parent = os.path.dirname(link)
        if not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        if os.path.islink(link):
            old_target = os.readlink(link)
            notes.append("%s: 原软链接 -> %s" % (inst["label"], old_target))
            os.unlink(link)
        elif os.path.isdir(link):
            old_backup = link + ".old_" + stamp
            n = 1
            while os.path.lexists(old_backup):
                old_backup = link + ".old_%s_%d" % (stamp, n)
                n += 1
            os.rename(link, old_backup)
            notes.append("%s: 旧数据已保留在 %s" % (inst["label"], old_backup))
        elif os.path.lexists(link):
            raise RuntimeError("无法处理数据路径：%s" % link)
        os.symlink(new_root, link)
        notes.append("%s: 已链接 -> %s" % (inst["label"], new_root))
    return notes


def data_backup(bid, dest, stage):
    inst = find_instance(bid)
    if not inst:
        return {"ok": False, "output": "找不到实例：%s" % bid}
    root, group = _instances_sharing_root(bid)
    if not os.path.isdir(root):
        return {"ok": False, "output": "当前聊天数据目录不存在：%s" % root}
    dest = _expand_path(dest)
    if _is_inside(dest, root):
        return {"ok": False, "output": "备份保存目录不能放在正在使用的聊天数据目录内"}
    try:
        os.makedirs(dest, exist_ok=True)
    except Exception as e:
        return {"ok": False, "output": "无法创建备份目录：%s" % e}
    if not os.path.isdir(dest):
        return {"ok": False, "output": "备份保存路径不是目录：%s" % dest}

    stage("正在退出相关微信实例：%s" % "、".join(i["label"] for i in group))
    names = _quit_instances(group)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup_root = os.path.join(dest, "WeChat_%s_%s" % (_safe_name(inst["label"]), stamp))
    n = 1
    while os.path.lexists(backup_root):
        backup_root = os.path.join(dest, "WeChat_%s_%s_%d" % (_safe_name(inst["label"]), stamp, n))
        n += 1
    try:
        os.makedirs(backup_root, exist_ok=False)
    except Exception as e:
        return {"ok": False, "output": "无法创建备份文件夹：%s" % e}
    target = os.path.join(backup_root, "xwechat_files")
    stage("正在备份聊天数据到 %s（数据量大时可能需要较长时间）..." % backup_root)
    code, out, err = run(["ditto", root, target], timeout=None)
    if code != 0:
        run(["rm", "-rf", backup_root], timeout=120)
        return {"ok": False, "output": "备份失败：%s%s" % (out, err)}
    try:
        with open(os.path.join(backup_root, "wechat_backup_info.json"), "w", encoding="utf-8") as f:
            json.dump({"label": inst["label"], "bundle_id": bid, "source": root,
                       "created": time.strftime("%Y-%m-%d %H:%M:%S")}, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return {"ok": True, "output": "备份完成：%s\n数据目录：%s\n已退出实例：%s（操作完成后请重新打开微信）"
                                  % (backup_root, target, "、".join(names))}


def data_move(bid, dest, stage):
    inst = find_instance(bid)
    if not inst:
        return {"ok": False, "output": "找不到实例：%s" % bid}
    root, group = _instances_sharing_root(bid)
    if not os.path.isdir(root):
        return {"ok": False, "output": "当前聊天数据目录不存在：%s" % root}
    dest = _expand_path(dest)
    if not dest:
        return {"ok": False, "output": "请输入目标目录"}
    if os.path.basename(os.path.normpath(dest)) == "xwechat_files":
        final_root = dest
        dest_parent = os.path.dirname(dest)
    else:
        dest_parent = dest
        final_root = os.path.join(dest, "xwechat_files")
    if os.path.realpath(final_root) == os.path.realpath(root) or _is_inside(final_root, root):
        return {"ok": False, "output": "目标位置不能是当前数据目录或位于当前数据目录内"}
    try:
        os.makedirs(dest_parent, exist_ok=True)
    except Exception as e:
        return {"ok": False, "output": "无法创建目标目录：%s" % e}
    if not os.path.isdir(dest_parent):
        return {"ok": False, "output": "目标路径不可用：%s" % dest_parent}
    if os.path.lexists(final_root):
        return {"ok": False, "output": "目标数据目录已存在：%s" % final_root}
    try:
        _check_space(root, dest_parent)
    except Exception as e:
        return {"ok": False, "output": str(e)}
    stage("正在退出相关微信实例：%s" % "、".join(i["label"] for i in group))
    names = _quit_instances(group)
    stage("正在复制聊天数据到新位置 %s（数据量大时可能需要较长时间）..." % final_root)
    code, out, err = run(["ditto", root, final_root], timeout=None)
    if code != 0:
        run(["rm", "-rf", final_root], timeout=120)
        return {"ok": False, "output": "复制数据失败：%s%s" % (out, err)}
    stage("正在切换软链接...")
    try:
        notes = _switch_group_links(group, final_root)
    except Exception as e:
        return {"ok": False, "output": "数据已复制到 %s，但切换软链接失败：%s" % (final_root, e)}
    return {"ok": True, "output": "搬家完成：\n新数据位置：%s\n已退出实例：%s（操作完成后请重新打开微信）\n%s"
                                  % (final_root, "、".join(names), "\n".join(notes))}


def data_restore(bid, source, stage):
    inst = find_instance(bid)
    if not inst:
        return {"ok": False, "output": "找不到实例：%s" % bid}
    src = _source_data_root(source)
    if not src:
        return {"ok": False, "output": "所选目录不是有效的微信聊天数据目录（应包含 xwechat_files）：%s"
                                       % _expand_path(source)}
    root, group = _instances_sharing_root(bid)
    if os.path.realpath(src) == os.path.realpath(root):
        return {"ok": False, "output": "所选备份就是当前数据目录，无需恢复"}
    if os.path.isdir(root) and _is_inside(src, root):
        return {"ok": False, "output": "不能从当前数据目录内部恢复"}
    parent = os.path.dirname(root)
    try:
        os.makedirs(parent, exist_ok=True)
    except Exception as e:
        return {"ok": False, "output": "无法准备恢复目录：%s" % e}
    try:
        _check_space(src, parent)
    except Exception as e:
        return {"ok": False, "output": str(e)}
    stamp = time.strftime("%Y%m%d_%H%M%S")
    restored_root = os.path.join(parent, "xwechat_files.restored_%s" % stamp)
    n = 1
    while os.path.lexists(restored_root):
        restored_root = os.path.join(parent, "xwechat_files.restored_%s_%d" % (stamp, n))
        n += 1
    stage("正在退出相关微信实例：%s" % "、".join(i["label"] for i in group))
    names = _quit_instances(group)
    stage("正在复制备份数据到 %s（数据量大时可能需要较长时间）..." % restored_root)
    code, out, err = run(["ditto", src, restored_root], timeout=None)
    if code != 0:
        run(["rm", "-rf", restored_root], timeout=120)
        return {"ok": False, "output": "恢复复制失败：%s%s" % (out, err)}
    stage("正在切换软链接...")
    try:
        notes = _switch_group_links(group, restored_root)
    except Exception as e:
        return {"ok": False, "output": "数据已复制到 %s，但切换软链接失败：%s" % (restored_root, e)}
    return {"ok": True, "output": "恢复完成：\n已恢复数据：%s\n当前数据位置：%s\n已退出实例：%s（操作完成后请重新打开微信）\n%s"
                                  % (src, restored_root, "、".join(names), "\n".join(notes))}


def data_link(bid, source, stage):
    inst = find_instance(bid)
    if not inst:
        return {"ok": False, "output": "找不到实例：%s" % bid}
    src = _source_data_root(source)
    if not src:
        return {"ok": False, "output": "所选目录不是有效的微信聊天数据目录（应包含 xwechat_files）：%s"
                                       % _expand_path(source)}
    root, group = _instances_sharing_root(bid)
    if os.path.realpath(src) == os.path.realpath(root):
        return {"ok": False, "output": "所选目录已经是当前使用的数据目录"}
    stage("正在退出相关微信实例：%s" % "、".join(i["label"] for i in group))
    names = _quit_instances(group)
    stage("正在把软链接指向已有数据目录（不复制数据）...")
    try:
        notes = _switch_group_links(group, src)
    except Exception as e:
        return {"ok": False, "output": "切换软链接失败：%s" % e}
    return {"ok": True, "output": "仅链接完成：\n新数据目录：%s\n未复制或修改聊天数据\n已退出实例：%s（操作完成后请重新打开微信）\n%s"
                                  % (src, "、".join(names), "\n".join(notes))}


def run_data_operation(op, bid, path, stage):
    if op == "backup":
        return data_backup(bid, path, stage)
    if op == "move":
        return data_move(bid, path, stage)
    if op == "restore":
        return data_restore(bid, path, stage)
    if op == "link":
        return data_link(bid, path, stage)
    return {"ok": False, "output": "未知操作：%s" % op}


def start_job(kind, fn):
    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[jid] = {"id": jid, "kind": kind, "status": "running", "ok": None,
                     "output": "任务已开始...", "started": time.time()}

    def set_stage(msg):
        with JOBS_LOCK:
            if jid in JOBS:
                JOBS[jid]["output"] = msg

    def worker():
        try:
            res = fn(set_stage)
            with JOBS_LOCK:
                JOBS[jid].update(status="done", ok=bool(res.get("ok")),
                                 output=res.get("output", ""))
        except Exception as e:
            with JOBS_LOCK:
                JOBS[jid].update(status="done", ok=False, output="操作异常：%s" % e)

    threading.Thread(target=worker, daemon=True).start()
    return jid


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(HTML_PATH, "r", encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html")
            except Exception as e:
                self._send(500, "<h1>无法读取 index.html</h1><pre>%s</pre>" % e, "text/html")
        elif path == "/api/status":
            self._send(200, json.dumps(get_status(), ensure_ascii=False))
        elif path == "/api/job":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            jid = (qs.get("id") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            if not job:
                self._send(404, json.dumps({"ok": False, "error": "job not found"}, ensure_ascii=False))
            else:
                self._send(200, json.dumps({"ok": True, "job": job}, ensure_ascii=False))
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send(404, json.dumps({"error": "not found"}, ensure_ascii=False))

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            params = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            params = {}
        path = self.path.split("?", 1)[0]

        if path == "/api/resign":
            mode = params.get("mode", "both")
            if mode not in ("main", "work", "both", "all", "clones", "clone"):
                self._send(400, json.dumps({"ok": False, "output": "非法参数 mode"}, ensure_ascii=False))
                return
            if mode == "all":
                result = resign_all()
            elif mode == "clones":
                result = update_all_clones()
            elif mode == "clone":
                result = update_clone(params.get("bundle_id", ""))
            else:
                result = resign(mode)
            result["status"] = get_status()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/rollback":
            which = params.get("which", "main")
            if which not in ("main", "work"):
                self._send(400, json.dumps({"ok": False, "output": "非法参数 which"}, ensure_ascii=False))
                return
            result = rollback(which)
            result["status"] = get_status()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/create":
            name = params.get("name", "")
            bid = params.get("bundle_id") or None
            data_from = params.get("data_from") or None
            result = create_clone(name, bid, data_from)
            result["status"] = get_status()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/delete":
            bid = params.get("bundle_id", "")
            result = delete_clone(bid)
            result["status"] = get_status()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/open":
            app = params.get("path", "")
            result = open_app(app)
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/rebuild":
            bid = params.get("bundle_id", "")
            result = rebuild_missing(bid, params.get("name"))
            result["status"] = get_status()
            self._send(200, json.dumps(result, ensure_ascii=False))
        elif path == "/api/update_all":
            jid = start_job("update_all", lambda stage: update_all_to_latest(stage))
            self._send(200, json.dumps({"ok": True, "job": jid, "output": "正在检查 App Store 最新版本..."}, ensure_ascii=False))
        elif path == "/api/data_operation":
            op = params.get("op", "")
            bid = params.get("bundle_id", "")
            target_path = params.get("path", "")
            if op not in ("backup", "move", "restore", "link"):
                self._send(400, json.dumps({"ok": False, "output": "非法操作：%s" % op}, ensure_ascii=False))
                return
            if not bid or not str(target_path).strip():
                self._send(400, json.dumps({"ok": False, "output": "请选择微信实例并填写/选择目录"}, ensure_ascii=False))
                return
            jid = start_job(op, lambda stage: run_data_operation(op, bid, target_path, stage))
            self._send(200, json.dumps({"ok": True, "job": jid, "output": "任务已开始..."}, ensure_ascii=False))
        elif path == "/api/choose_folder":
            prompt = params.get("prompt") or "选择目录"
            prompt = prompt.replace("\\", "\\\\").replace('"', '\\"')
            script = 'POSIX path of (choose folder with prompt "%s")' % prompt
            code, out, err = run(["osascript", "-e", script], timeout=300)
            if code == 0 and out.strip():
                self._send(200, json.dumps({"ok": True, "path": out.strip()}, ensure_ascii=False))
            else:
                self._send(200, json.dumps({"ok": False, "output": "未选择目录"}, ensure_ascii=False))
        else:
            self._send(404, json.dumps({"error": "not found"}, ensure_ascii=False))


def pick_port(start=8899):
    for p in range(start, start + 30):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    return start


_env_port = os.environ.get("PORT", "").strip()
PORT = int(_env_port) if _env_port.isdigit() else pick_port(8899)


def main():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    httpd.daemon_threads = True
    url = "http://127.0.0.1:%d/" % PORT
    print("=" * 54)
    print(" 微信双开重签工具已启动")
    print(" 浏览器打开： %s" % url)
    print(" 关闭本窗口或按 Ctrl+C 即可停止")
    print("=" * 54)
    if os.environ.get("NO_BROWSER") != "1":
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
