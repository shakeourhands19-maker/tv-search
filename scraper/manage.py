#!/usr/bin/env python3
"""GitHub の Issue「追加: 名前」「削除: 名前」で config/artists.json を更新する。

追加: 名前                → グループ名として登録
追加: 名前、別名1、別名2   → 別名（メンバー名など）も検索語に入れる
削除: 名前                → 登録を外す
"""
import hashlib
import json
import os
import re
import sys
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "artists.json")


def norm(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or "").lower())


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "", norm(name))
    return s[:20] if s else "a" + hashlib.md5(name.encode()).hexdigest()[:8]


def out(msg):
    print(msg)
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as f:
            f.write(f"msg={msg}\n")


def main():
    title = unicodedata.normalize("NFKC", os.environ.get("ISSUE_TITLE", "")).strip()
    m = re.match(r"^(追加|削除)\s*[:：]\s*(.+)$", title)
    if not m:
        out("タイトルが「追加: 名前」または「削除: 名前」の形ではありませんでした。")
        sys.exit(0)
    action, rest = m.group(1), m.group(2)
    words = [w.strip() for w in re.split(r"[、,，/／]", rest) if w.strip()]
    if not words:
        out("名前が空でした。")
        sys.exit(0)
    name = words[0]

    with open(CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    found = next((a for a in cfg["artists"]
                  if norm(a["name"]) == norm(name) or norm(name) in [norm(t) for t in a["group_terms"]]), None)

    if action == "追加":
        if found:
            added = [w for w in words[1:] if norm(w) not in [norm(t) for t in found["group_terms"] + found["member_terms"]]]
            found["member_terms"] += added
            msg = f"「{found['name']}」はすでに登録済みです。" + (f"別名 {'・'.join(added)} を追加しました。" if added else "")
        else:
            ids = {a["id"] for a in cfg["artists"]}
            aid = slug(name)
            while aid in ids:
                aid += "x"
            cfg["artists"].append({
                "id": aid, "name": name, "group_terms": [name], "member_terms": words[1:],
                "member_requires_group": False, "official": {}, "tvtokyo_talent": [],
                "news_query": f'"{name}" 出演',
            })
            msg = f"「{name}」を登録しました" + (f"（別名：{'・'.join(words[1:])}）" if words[1:] else "") + "。番組表・歌番組公式サイト・ニュースから探します。"
    else:
        if not found:
            out(f"「{name}」は登録されていませんでした。")
            sys.exit(0)
        cfg["artists"].remove(found)
        msg = f"「{found['name']}」の登録を外しました。"

    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    out(msg)


if __name__ == "__main__":
    main()
