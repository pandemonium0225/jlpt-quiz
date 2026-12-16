#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
從 Notion 抓「日文文章」與「日文文法」的內容，自動生成原句複習題庫。

產出：site/quiz.json

題型：
  vocab   語彙穴埋め   — 來源：文章頁面中使用者手動標記（粗體／背景色）的詞
  grammar 文法填空     — 來源：日文文法頁面的例句
  connect 接續方式     — 來源：日文文法頁面的接續方式表格

環境變數（也可寫在專案根目錄的 .env，已被 .gitignore 排除；環境變數優先）：
  NOTION_TOKEN      Notion internal integration token
  ARTICLES_PAGE_ID  「日文文章」父頁面 ID
  GRAMMAR_PAGE_ID   「日文文法」頁面 ID
  OPENAI_API_KEY    --ai-review 使用的 OpenAI API key
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

if __package__:
    from .quiz_report import Diagnostics, diagnose, make_report, read_bank, revision, write_report
    from .ai_review import Reviewer
    from .batch_review import BatchReviewer
else:
    from quiz_report import Diagnostics, diagnose, make_report, read_bank, revision, write_report
    from ai_review import Reviewer
    from batch_review import BatchReviewer

API = "https://api.notion.com/v1"
VERSION = "2022-06-28"


def load_dotenv(path):
    """讀 KEY=VALUE 格式的 .env；已存在的環境變數不會被覆蓋。"""
    try:
        f = open(path, encoding="utf-8-sig")
    except FileNotFoundError:
        return
    with f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, _, value = line.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

TOKEN = os.environ.get("NOTION_TOKEN", "").strip()
ARTICLES_ID = os.environ.get("ARTICLES_PAGE_ID", "").strip()
GRAMMAR_ID = os.environ.get("GRAMMAR_PAGE_ID", "").strip()

OUT = os.path.join(os.path.dirname(__file__), "..", "site", "quiz.json")

# 時間戳記等不該被當成生詞的標記
NOISE = re.compile(r"^[\s\[\]\(\)（）0-9:：.。、,，\-–—~〜<>→]*$")
DIGIT = re.compile(r"[0-9０-９]")  # 金額、年齡、數量等含數字的標記不適合當語彙題
TIMESTAMP = re.compile(r"^\s*[\[（]?\s*\d{1,2}:\d{2}(?::\d{2})?\s*[\]）]?(?:\s*[–—-]+>?\s*\d{1,2}:\d{2}(?::\d{2})?\s*[\]）]?)?\s*")
KANA_ONLY = re.compile(r"^[ぁ-んァ-ヴー]+$")
FURIGANA = re.compile(r"(?<=[一-龯々〆ヶ])（[ぁ-んァ-ヴー・\s]+）")
BLANK = "［　］"
TEXT_BLOCKS = {"paragraph", "bulleted_list_item", "numbered_list_item", "callout", "toggle"}
PAIRS = {"「": "」", "『": "』", "（": "）", "【": "】", "［": "］"}


def normalize_text(text):
    """統一括號與日文問驚號；保留小數、原有語意和句末標點。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.translate(str.maketrans({"(": "（", ")": "）", "?": "？", "!": "！"})).strip()


def surface(text):
    """比較用文字：讀音、空白差異不應變成不同選項。"""
    return re.sub(r"\s+", "", FURIGANA.sub("", normalize_text(text)))


def balanced(text):
    stack = []
    for ch in text:
        if ch in PAIRS:
            stack.append(PAIRS[ch])
        elif ch in PAIRS.values():
            if not stack or stack.pop() != ch:
                return False
    return not stack


def sentences(text):
    """只在引號／括號外斷句，避免把對話的後半截變成題幹。"""
    stack, start = [], 0
    for i, ch in enumerate(text):
        if ch in PAIRS:
            stack.append(PAIRS[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
        if not stack and ch in "。！？\n":
            # 連續的問驚號留在同一句。
            if i + 1 < len(text) and text[i + 1] in "。！？":
                continue
            if text[start:i + 1].strip():
                yield text[start:i + 1].strip()
            start = i + 1
    if text[start:].strip():
        yield text[start:].strip()


# --------------------------------------------------------------------------
# Notion API
# --------------------------------------------------------------------------
API_ATTEMPTS = 6


def retry_delay(error, attempt):
    """暫時性錯誤的等待秒數：指數退避，但 429 至少等到 Notion 指定的 Retry-After。

    Notion 限流平均每秒約 3 次；文法改成逐一讀子頁面後請求變多，曾收到 retry_after 10 秒，
    原本只等 1、2、4 秒就放棄，整次更新失敗。
    """
    try:
        requested = float(error.headers.get("Retry-After", 0))
    except (AttributeError, TypeError, ValueError):
        requested = 0
    return max(requested, 2 ** attempt)


def api_get(path):
    req = urllib.request.Request(
        API + path,
        headers={
            "Authorization": "Bearer " + TOKEN,
            "Notion-Version": VERSION,
            "Content-Type": "application/json",
        },
    )
    for attempt in range(API_ATTEMPTS):
        last = attempt == API_ATTEMPTS - 1
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 504) and not last:
                time.sleep(retry_delay(e, attempt))
                continue
            body = e.read().decode("utf-8", "replace")[:400]
            raise SystemExit("Notion API %s on %s\n%s" % (e.code, path, body))
        except urllib.error.URLError:
            if not last:
                time.sleep(2 ** attempt)
                continue
            raise
    raise SystemExit("Notion API unreachable: " + path)


def children(block_id):
    """取得某個 block / page 的所有子 block（自動分頁）。"""
    out, cursor = [], None
    while True:
        path = "/blocks/%s/children?page_size=100" % block_id.replace("-", "")
        if cursor:
            path += "&start_cursor=" + cursor
        data = api_get(path)
        out.extend(data.get("results", []))
        if not data.get("has_more"):
            return out
        cursor = data.get("next_cursor")


# --------------------------------------------------------------------------
# rich text 處理
# --------------------------------------------------------------------------
def rt_plain(rich):
    return normalize_text("".join(t.get("plain_text", t.get("text", {}).get("content", "")) for t in rich))


def block_rich(b):
    body = b.get(b.get("type"), {})
    return body.get("rich_text", []) or []


def block_text(b):
    return rt_plain(block_rich(b))


def is_marked(token):
    """使用者手動標記：粗體或非預設背景／文字色。"""
    a = token.get("annotations", {})
    return bool(a.get("bold")) or a.get("color", "default") != "default"


def marked_terms(rich, grammar=False, diagnostics=None, **context):
    """抽出連續的標記片段，過濾掉時間戳之類的雜訊。"""
    terms, buf = [], ""
    for t in rich:
        if is_marked(t):
            buf += t.get("plain_text", t.get("text", {}).get("content", ""))
        else:
            if buf:
                terms.append(buf)
                buf = ""
    if buf:
        terms.append(buf)

    clean = []
    for term in terms:
        term = normalize_text(term).strip(" 、。，,。！？：:；;")
        # 先判斷原字串：「00:00:00 –> 00:00:35」若先切掉開頭時間戳，剩下的殘片會漏網
        if NOISE.match(term):
            diagnose(diagnostics, "mark_noise", "grammar" if grammar else "vocab", target=term, **context)
            continue
        term = TIMESTAMP.sub("", term).strip()
        if not term or NOISE.match(term) or DIGIT.search(term) or re.search(r"[〜～＋→：:]", term):
            diagnose(diagnostics, "mark_noise", "grammar" if grammar else "vocab", target=term, **context)
            continue
        plain = surface(term)
        if (len(plain) < 2 and not grammar) or not balanced(term) or re.search(r"[。！？\n]", term):
            diagnose(diagnostics, "mark_fragment", "grammar" if grammar else "vocab", target=term, **context)
            continue
        if not grammar and len(plain) <= 3 and KANA_ONLY.match(plain):
            # 純假名的短片段多半是文法碎片（きゃ／のって／ずつ），不是詞彙
            diagnose(diagnostics, "short_kana", "vocab", target=term, **context)
            continue
        clean.append(term)
    return clean


def strip_ts(text):
    return "\n".join(TIMESTAMP.sub("", line).strip() for line in normalize_text(text).splitlines()).strip()


SPEECH_END = re.compile(
    r"(?:です|ます|ました|ません|でした|でしょう|だろう|だった|ください|"
    r"ている|でいる|てる|でる|なった|かった|ない)(?:よね|ね|よ|か|かな)?$"
)
QUESTION_END = re.compile(r"(?:です|ます|でした|ました|ません|でしょう)か$")
NEXT_SENTENCE = r"(?:そして|それから|なので|でも|一方|もう|やっぱ|そりゃ|それは|その時|私[はも]|今日[はも]|明日[はも])"


def restore_punctuation(text, protected=()):
    """補逐字稿標點，只插入標點／整理分隔空白，不改詞彙與活用。

    以空白、換行、明確句尾與接續語推定句界；不在讀音、引號或標記答案內動手。
    無法細分的片段保留整段，不再因缺少標點淘汰。這不是語意重寫。
    """
    text = strip_ts(text)
    if not text or not balanced(text):
        return text
    guarded = set()
    stack = []
    for i, ch in enumerate(text):
        if ch in PAIRS:
            stack.append(PAIRS[ch])
        if stack:
            guarded.add(i)
        if stack and ch == stack[-1]:
            stack.pop()
    for term in protected:
        for match in re.finditer(re.escape(term), text):
            # 標記內的空白不是斷句依據。
            guarded.update(range(match.start() + 1, match.end()))

    edits = []
    for match in re.finditer(r"\s+", text):
        start, end = match.span()
        if start in guarded or not start or end == len(text):
            continue
        left, right = text[:start], text[end:]
        plain = FURIGANA.sub("", left)
        # 表情符號不影響前面的口語句尾辨識，顯示時保留。
        tail = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\ufe0f]+$", "", plain)
        if left[-1] in "。！？、：；」』" or right[0] in "。！？、：；」』":
            continue
        if re.search(r"[A-Za-z0-9]$", left) and re.match(r"[A-Za-z0-9]", right):
            continue  # 例如 Bite Size、4.5 %，不破壞外文與數值。
        if not re.search(r"[ぁ-んァ-ヴ一-龯]", plain):
            continue
        # 句尾後還接引用／條件等成分時，句子尚未結束。
        continues = re.match(r"(?:という|と言|と思|って|ので|のに|なら|けど|けれど)", right)
        explicit_end = re.search(r"(?:です|ます|ました|ません|でした|でしょう|ください)(?:よね|ね|よ|か)?$|(?:よね|ね|かな)$", tail)
        if SPEECH_END.search(tail) and not continues and (explicit_end or re.match(NEXT_SENTENCE, right)):
            separator = "？" if QUESTION_END.search(tail) else "。"
        elif re.search(r"(?:なくって|なくて|けど|けれど|ので|から|して|って|だし|あるし|たし|ますし|ですし|たら|なら|について)$", tail):
            separator = "、"
        else:
            separator = ""  # 助詞前後或詞內的排版空白直接接回。
        edits.append((start, end, separator))

    # 沒有空白時，只在明確句尾後緊接新句開頭的情況補句界。
    for match in re.finditer(r"(?:です|ます|ました|ません|でした)(?:よね|ね|よ|か)?(?=" + NEXT_SENTENCE + r")", text):
        at = match.end()
        if at not in guarded:
            edits.append((at, at, "？" if QUESTION_END.search(match.group()) else "。"))

    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    # 句末補點；已有標點、刪節號或接續符號時不重複加點。
    if (re.search(r"[ぁ-んァ-ヴ]", FURIGANA.sub("", text))
            and not re.search(r"[。！？、：；…→／＋][」』）]*$", text)
            and not re.search(r"[をにへがはも]$", text)):
        text += "？" if QUESTION_END.search(FURIGANA.sub("", text)) else "。"
    return text


def sentence_with(text, term, *, punctuated=False):
    """先補標點，再擷取含標記詞且括號完整的句子。"""
    text = text if punctuated else restore_punctuation(text, protected=[term])
    for s in sentences(text):
        # 「場所に」等仍缺後半句；補標點不能代替補造原文沒有的述語。
        if re.search(r"[をにへがはも]$", s):
            continue
        if term in s and len(s) > len(term) and balanced(s):
            return s
    return ""


# --------------------------------------------------------------------------
# 解析：日文文章（父頁面下的所有子頁面）
# --------------------------------------------------------------------------
def collect_vocab(parent_id, skip_ids, diagnostics=None):
    """回傳 [{term, sentence, hint, source}]"""
    items = []
    skip = {s.replace("-", "") for s in skip_ids}

    visited = set()

    def visit(pid, title, page_id):
        key = pid.replace("-", "")
        if key in skip or key in visited:
            return
        visited.add(key)
        blocks = children(pid)
        for i, b in enumerate(blocks):
            kind = b.get("type")
            if kind == "child_page":
                child_title = b["child_page"]["title"]
                print("  讀取文章：%s" % child_title, file=sys.stderr)
                visit(b["id"], child_title, b["id"])
                continue
            if b.get("has_children") and kind not in {"table", "child_database", "link_to_page"}:
                visit(b["id"], title, page_id)
            if kind not in TEXT_BLOCKS:
                continue
            rich = block_rich(b)
            source_url = "https://www.notion.so/" + page_id.replace("-", "") + "#" + b["id"].replace("-", "")
            context = dict(source=title, source_url=source_url, text=block_text(b))
            terms = marked_terms(rich, diagnostics=diagnostics, **context)
            if not terms:
                continue
            para = block_text(b)
            prepared = restore_punctuation(para, protected=terms)
            raw = "".join(t.get("plain_text", t.get("text", {}).get("content", "")) for t in rich)

            # 找緊接在後面的 📝 翻譯
            hint = ""
            for nxt in blocks[i + 1:]:
                if not block_text(nxt) and nxt.get("type") == "paragraph":
                    continue
                if nxt.get("type") == "quote":
                    q = block_text(nxt).strip()
                    if q.startswith("📝"):
                        hint = q.lstrip("📝").strip()
                break

            for term in terms:
                sent = sentence_with(prepared, term, punctuated=True)
                if not sent or sent.count(term) != 1:
                    diagnose(diagnostics, "sentence_missing", "vocab", target=term, **context)
                    continue
                remainder = surface(sent.replace(term, "", 1))
                # 詞條＋中文解釋、補充說明標籤不是日文例句。
                if len(re.findall(r"[ぁ-んァ-ヴ]", remainder)) < 3 or "：" in remainder:
                    diagnose(diagnostics, "context_missing", "vocab", target=term, **context)
                    continue
                # 整行都被標記（標題、目錄）挖空後沒有語境，無法作答
                if not sent.replace(term, "", 1).strip(" 　。、！？?!「」『』"):
                    diagnose(diagnostics, "context_missing", "vocab", target=term, **context)
                    continue
                items.append({
                    "term": term,
                    "sentence": sent,
                    "source_text": raw if prepared != strip_ts(para) else "",
                    "punctuation_restored": prepared != strip_ts(para),
                    "hint": hint,
                    "source": title,
                    "source_url": source_url,
                    "origin_key": b["id"].replace("-", "") + ":mark:" + surface(term),
                })
    visit(parent_id, "日文文章", parent_id)
    return items


# --------------------------------------------------------------------------
# 解析：日文文法
# --------------------------------------------------------------------------
def clean_title(name):
    """去掉注音括號，並只留「：」之前的名稱（之後是說明文字）。"""
    name = FURIGANA.sub("", name)
    head = re.split(r"[：:]", name, maxsplit=1)[0].strip()
    return head or name.strip()


def section_label(b):
    """區段標題（問題解析／接續方式／例句…）的文字；不是區段標題則回 None。

    早期筆記用 heading，現在的筆記把區段標題寫成「整段粗體」的段落。
    日文例句一定含假名，所以只有「整段粗體且不含假名」才算標題，整句加粗的例句不受影響。
    """
    kind = b.get("type") or ""
    if kind.startswith("heading_"):
        return block_text(b).strip()
    if kind != "paragraph":
        return None
    tokens = [t for t in block_rich(b) if rt_plain([t])]
    text = block_text(b).strip()
    if (tokens and all(t.get("annotations", {}).get("bold") for t in tokens)
            and not re.search(r"[ぁ-んァ-ヴ]", FURIGANA.sub("", text))):
        return text
    return None


def collect_grammar(page_id, _pages=None, diagnostics=None, title=""):
    """回傳 [{title, rules:[(接続, 例)], examples:[(日文, 中文)]}]

    文法點有三種寫法，可以混用：
      - 子頁面：頁面標題就是文法點（「日文文法」現在只放子頁面清單，title 由上層傳入）
      - 頁內以「【」開頭的 heading（早期全部寫在「日文文法」同一頁）
      - 「🔹 ① 〜たら（…）」段落：合併頁裡的各個文法點，各自有問題解析／接續方式／例句；
        合併頁本身（例：仮定の表現）只是總覽，不再把幾個文法點的接續表混成一則
    """
    pages = set() if _pages is None else _pages
    key = page_id.replace("-", "")
    if key in pages:
        return []
    pages.add(key)
    entries, section, skip_quote = [], "", False
    umbrellas = set()  # 拆成【】或 🔹 小節的上層項目；本身沒有內容是正常的，不列入診斷

    def start(name, block_id=""):
        anchor = "#" + block_id.replace("-", "") if block_id else ""
        entry = {"title": name, "rules": [], "examples": [], "targets": {}, "source_texts": {},
                 "example_ids": {}, "rule_ids": [], "source_url": "https://www.notion.so/" + key + anchor}
        entries.append(entry)
        return entry

    page_entry = start(clean_title(title)) if clean_title(title) else None
    cur = parent = page_entry

    def walk(pid, seen):
        key = pid.replace("-", "")
        if key in seen:
            return
        seen.add(key)
        for block in children(pid):
            yield block
            if block.get("has_children") and block.get("type") not in {"table", "child_page", "child_database"}:
                yield from walk(block["id"], seen)

    for b in walk(page_id, set()):
        t = b.get("type") or ""
        if t == "child_page":
            entries.extend(collect_grammar(b["id"], pages, diagnostics, b["child_page"].get("title", "")))
            continue

        text = block_text(b).strip()

        # 文法點標題以「【」開頭；實際頁面是 heading_2，不依賴層級
        if t.startswith("heading_") and text.startswith("【"):
            match = re.match(r"^【([^】]+)】", text)
            name = clean_title(match.group(1)) if match else ""
            if not name:
                continue
            if page_entry is not None:
                umbrellas.add(id(page_entry))
            cur = parent = start(name, b["id"])
            section = ""
            continue

        # 合併頁的小節：「🔹 ① 〜たら（仮定・確定条件）」→「〜たら（仮定・確定条件）」
        if (t in TEXT_BLOCKS or t.startswith("heading_")) and text.startswith("🔹"):
            name = clean_title(re.sub(r"^[\s①-⑳]+", "", text[len("🔹"):]))
            if name:
                if parent is not None:
                    umbrellas.add(id(parent))
                cur = start(name, b["id"])
                section = ""
                continue

        if cur is None:
            continue

        head = section_label(b)
        if head is not None:
            if "接続" in head or "接續" in head:
                section = "rules"
            elif "例句" in head or "例文" in head:
                section = "examples"
            else:
                section = ""
            continue

        if t == "table" and section == "rules":
            rows = [r for r in children(b["id"]) if r.get("type") == "table_row"]
            header = b["table"].get("has_column_header")
            for idx, r in enumerate(rows):
                if header and idx == 0:
                    continue
                cells = r["table_row"]["cells"]
                if len(cells) < 2:
                    diagnose(diagnostics, "rule_incomplete", "connect", source=cur["title"], source_url=cur["source_url"])
                    continue
                left = rt_plain(cells[0]).strip()
                right = rt_plain(cells[1]).strip()
                if left and right:
                    cur["rules"].append([left, right])
                    cur["rule_ids"].append(r.get("id", b["id"] + ":" + str(idx)).replace("-", ""))
                else:
                    diagnose(diagnostics, "rule_incomplete", "connect", source=cur["title"],
                             source_url=cur["source_url"], text=left + " | " + right)
            continue

        if section == "examples":
            if t in TEXT_BLOCKS:
                jp = block_text(b).strip()
                skip_quote = jp.startswith(("×", "✗", "✕", "❌"))
                if skip_quote:
                    # 筆記用「×」標的是錯誤示範（例：×一生懸命練習した。ただし、試合に負けた。），
                    # 不能當作有正解的例句；緊接的 📝 說明也一併略過，不接到上一句。
                    diagnose(diagnostics, "negative_example", "grammar", source=cur["title"],
                             source_url=cur["source_url"], text=jp)
                elif jp and re.search(r"[ぁ-んァ-ヴ]", FURIGANA.sub("", jp)):
                    targets = marked_terms(block_rich(b), grammar=True, diagnostics=diagnostics,
                                           source=cur["title"], source_url=cur["source_url"], text=jp)
                    prepared = restore_punctuation(jp, protected=targets)
                    cur["examples"].append([prepared, ""])
                    cur["targets"][prepared] = targets
                    cur["example_ids"][prepared] = b["id"].replace("-", "")
                    if prepared != strip_ts(jp):
                        cur["source_texts"][prepared] = "".join(
                            token.get("plain_text", token.get("text", {}).get("content", ""))
                            for token in block_rich(b))
            elif t == "quote" and skip_quote:
                skip_quote = False
            elif t == "quote" and cur["examples"]:
                zh = block_text(b).strip().lstrip("📝").strip()
                if zh and not cur["examples"][-1][1]:
                    cur["examples"][-1][1] = zh

    for e in entries:
        if not e["rules"] and not e["examples"] and id(e) not in umbrellas:
            diagnose(diagnostics, "empty_grammar", "grammar", source=e["title"], source_url=e["source_url"])
    return [e for e in entries if e["rules"] or e["examples"]]


# --------------------------------------------------------------------------
# 出題
# --------------------------------------------------------------------------
def derive_keys(title):
    """從文法點標題推出句中會出現的關鍵字，例如「格助詞　から（起点）」→ ['から']。"""
    t = re.sub(r"（[^）]*）", "", normalize_text(title))
    m = re.search(r"「〜?([^」]+)」", t)
    if m:
        return [m.group(1)]
    if "　" in t:
        t = t.split("　", 1)[1]
    keys = []
    for part in re.split(r"／|\s+vs\.?\s+", t):
        part = part.strip().lstrip("〜～")
        if "＋" in part:
            part = part.split("＋")[-1]
        if part and not re.search(r"名詞|動詞|形容詞|辞書形|普通形|語幹|数量詞", part):
            keys.append(part)
    return list(dict.fromkeys(keys))


def category(title):
    return title.split("　")[0] if "　" in title else None


def grammar_family(entry):
    """有明確詞類標題就採用；否則僅用接續表可辨識的共同前接形式。"""
    explicit = category(entry["title"])
    if explicit:
        return explicit
    prefixes = [surface(rule).split("＋")[0] for rule, _ in entry["rules"]]
    if prefixes and all(p.startswith(("動詞", "可能形")) for p in prefixes):
        return "動詞接續"
    # 無法分類不代表同一類，避免將副詞、數量詞、句尾形式混在一起。
    return entry["title"]


# 接續欄的語意角色標籤，例如「名詞（起点・きてん）＋を＋移動動詞」→「起点」。
# 帶注音時只留漢字部分；純假名括號是注音，不是標籤。
ROLE_LABEL = re.compile(r"（([^（）]*[一-龯][^（）]*?)(?:・[ぁ-んァ-ヴー]+)?）")
# 括號開頭標了對照、別用法的列不是這個文法點的用法，拿來出題會說錯
ROLE_SKIP = re.compile(r"^[（(]\s*(対比|別用法|比較|参考)")
# 詞類名描述的是接續形式而非語意，當選項無法辨別用法
ROLE_POS = re.compile(r"^(名詞[A-Za-z]?|動詞|普通形|辞書形|可能形|数量詞?|固定数量|職業名詞"
                      r"|[なでいくた]?形容詞\w*|動詞\w*形|副詞|あまり|かなり)$")


def usage_role(rule):
    """接續欄描述的語意角色；描述的是接續形式而非語意時回 None。"""
    if ROLE_SKIP.search(rule):
        return None
    text = normalize_text(rule)
    tags = [t.strip() for t in ROLE_LABEL.findall(text) if t.strip()]
    tags = [t for t in tags if not ROLE_POS.match(t)]
    if tags:
        return tags[-1]
    head = FURIGANA.sub("", text).split("＋")[0].strip()
    if not head or ROLE_POS.match(head) or re.search(r"[ぁ-ん]$", head):
        return None      # 「場所に」帶著助詞，描述的是句型不是角色
    return head


def usage_rows(entry):
    """該文法點可用於用法辨識的列；同一則裡撞名的整組排除，因為無法分辨。"""
    rows = [(usage_role(rule), ex) for rule, ex in entry["rules"]]
    rows = [(role, ex) for role, ex in rows if role and ex]
    counts = {}
    for role, _ in rows:
        counts[role] = counts.get(role, 0) + 1
    return [(role, ex) for role, ex in rows if counts[role] == 1]


# 斷詞器是選配：沒裝就不出需要切詞的活用題，其餘題型不受影響。
# 純字典查表分不出「切る」（五段）與「見る」（一段），會生出「見らない」這種錯字。
try:
    import fugashi
    TAGGER = fugashi.Tagger()
except Exception:
    TAGGER = None

# 五段行別 →（て形語尾, た形語尾, 連用形母音, 未然形母音）
GODAN = {
    "カ": ("いて", "いた", "き", "か"), "ガ": ("いで", "いだ", "ぎ", "が"),
    "サ": ("して", "した", "し", "さ"),  "タ": ("って", "った", "ち", "た"),
    "ナ": ("んで", "んだ", "に", "な"),  "バ": ("んで", "んだ", "び", "ば"),
    "マ": ("んで", "んだ", "み", "ま"),  "ラ": ("って", "った", "り", "ら"),
    "ワア": ("って", "った", "い", "わ"),
}


def verb_forms(dictionary, ctype):
    """活用型已知時變化是確定的。認不得的活用型回空字典，不猜。"""
    if ctype.startswith("五段"):
        row = ctype.split("-")[1].replace("行", "")
        if row not in GODAN or len(dictionary) < 2:
            return {}
        te, ta, i, a = GODAN[row]
        if dictionary == "行く":                    # 唯一的音便例外
            te, ta = "って", "った"
        stem = dictionary[:-1]
        return {"辞書形": dictionary, "て形": stem + te, "た形": stem + ta,
                "ます形": stem + i, "ない形": stem + a + "ない"}
    if ctype.startswith(("上一段", "下一段")) and len(dictionary) >= 2:
        stem = dictionary[:-1]
        return {"辞書形": dictionary, "て形": stem + "て", "た形": stem + "た",
                "ます形": stem, "ない形": stem + "ない"}
    if ctype.startswith("サ行変格") and dictionary.endswith("する"):
        stem = dictionary[:-2]
        return {"辞書形": dictionary, "て形": stem + "して", "た形": stem + "した",
                "ます形": stem + "し", "ない形": stem + "しない"}
    if ctype.startswith("カ行変格"):
        return {"辞書形": "来る", "て形": "来て", "た形": "来た",
                "ます形": "来", "ない形": "来ない"}
    return {}


def verb_chunks(text):
    """切出動詞片段：動詞 token 加上緊跟的助動詞（ない／た／て）。
    回傳 [(起, 迄, 表記, 辞書形, 活用型, 形名)]。"""
    words = list(TAGGER(text))
    spans, pos = [], 0
    for w in words:
        spans.append((pos, pos + len(w.surface)))
        pos += len(w.surface)
    out = []
    for i, w in enumerate(words):
        f = w.feature
        if f.pos1 != "動詞" or getattr(f, "cType", "*") == "*":
            continue
        # orthBase 是這個詞自己的辞書形；lemma 會正規化（帰る→返る）也會還原可能形
        dictionary = getattr(f, "orthBase", None) or f.lemma
        start = spans[i][0]
        if dictionary == "する" and i and words[i - 1].feature.pos1 == "名詞":
            # 名詞＋する 是一個複合動詞：「勉強すれば」不能掉成「すれば」
            noun = getattr(words[i - 1].feature, "orthBase", None) or words[i - 1].surface
            dictionary, start = noun + "する", spans[i - 1][0]
        end, form = spans[i][1], None
        cform = getattr(f, "cForm", "") or ""
        if cform.startswith(("終止形", "連体形")):
            form = "辞書形"
        elif cform.startswith("連用形"):
            form = "て形"
        for j in range(i + 1, len(words)):
            nf = words[j].feature
            if nf.pos1 not in ("助動詞", "助詞") or nf.pos1 == "助詞" and words[j].surface not in ("て", "で"):
                break
            base = getattr(nf, "orthBase", None) or nf.lemma
            if base in ("ない", "ぬ"):
                form, end = "ない形", spans[j][1]
            elif base == "た":
                form, end = "た形", spans[j][1]
            elif words[j].surface in ("て", "で"):
                form, end = "て形", spans[j][1]
            else:
                break
        if form:
            out.append((start, end, text[start:end], dictionary, f.cType, form))
    return out


# 接續欄第一段描述要考的形。「可能形」本身已是辞書形（話せる）。
# 肯定與否定填進同一個空格往往都成立，只是語意相反，不併入同一組選項。
OPPOSITE = {"辞書形": "ない形", "ない形": "辞書形"}
# 「〜ように」前面接普通形，三種形填進去都成立：「忘れないように」是為了不忘，
# 「忘れたように」是裝作忘了。語意不同但都合法，所以彼此不當誘答。
PLAIN_FORMS = {"辞書形", "ない形", "た形"}
PLAIN_FORM_TAILS = {"ように"}

FORM_ALIAS = {"動詞辞書形": "辞書形", "辞書形": "辞書形", "可能形": "辞書形",
              "動詞た形": "た形", "た形": "た形", "動詞ない形": "ない形",
              "ない形": "ない形", "動詞て形": "て形", "て形": "て形"}


def furigana_prefix(text, count):
    """取 text 裡對應「去注音後前 count 個字」的片段，該字的注音一起帶走。"""
    readings = list(FURIGANA.finditer(text))
    hidden = {i for m in readings for i in range(m.start(), m.end())}
    plain = [i for i in range(len(text)) if i not in hidden]
    if count <= 0:
        return ""
    if count >= len(plain):
        return text
    end = plain[count - 1] + 1
    for reading in readings:
        if reading.start() == end:
            end = reading.end()
    return text[:end]


def conjugation_target(rule, example):
    """依接續欄在例句裡定位要挖的動詞片段；不是剛好一個就放棄。"""
    if not TAGGER:
        return None
    parts = [p.strip() for p in surface(rule).split("＋") if p.strip()]
    if len(parts) < 2:
        return None
    want = FORM_ALIAS.get(parts[0])
    if not want:
        return None
    tail, text, hits = parts[1], surface(example), []
    for _, end, chunk, dictionary, ctype, form in verb_chunks(text):
        if form != want:
            continue
        rest = text[end:]
        if tail in ("名詞", "動詞", "形容詞", "副詞"):
            following = next(iter(TAGGER(rest)), None)
            matched = following is not None and following.feature.pos1 == tail
        else:
            matched = bool(rest) and rest.startswith(tail.split("／")[0])
        if matched:
            hits.append((chunk, dictionary, ctype))
    return hits[0] if len(hits) == 1 else None


# 接續表的例欄有時寫成「静かだ → 静かで」，原形與變化形都給了。
ARROW = re.compile(r"\s*[→⇒]\s*")


def inflection_pair(example):
    """例欄是「原形 → 變化形」時回傳這一組，否則 None。"""
    parts = ARROW.split(normalize_text(example))
    if len(parts) != 2:
        return None
    base, inflected = parts[0].strip(), parts[1].strip()
    if not base or not inflected or base == inflected:
        return None
    return base, inflected


def common_prefix(a, b):
    """語幹＝原形與變化形的共同前綴。注音在兩邊相同，直接比對即可。"""
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return a[:i]


def blank_sentence(sent, keys):
    """在句中挖掉關鍵字；關鍵字出現次數不是剛好一次就放棄，避免挖錯位置。
    比對時先把注音遮掉，才不會誤中讀音裡的假名。"""
    sent = normalize_text(sent)
    if not balanced(sent) or BLANK in sent:
        return None
    # 建立去讀音後的索引，挖空時連同答案的讀音一起移除。
    readings = list(FURIGANA.finditer(sent))
    hidden = {i for m in readings for i in range(m.start(), m.end())}
    positions = [i for i in range(len(sent)) if i not in hidden]
    plain = "".join(sent[i] for i in positions)
    keys = list(dict.fromkeys(surface(k) for k in keys if surface(k)))
    hits = [(m.start(), k) for k in keys for m in re.finditer(re.escape(k), plain)]
    # 例如「なければよかった」與「よかった」重疊時，以較完整者為準。
    hits = [(i, k) for i, k in hits if not any(
        j <= i and i + len(k) <= j + len(other) and len(other) > len(k)
        for j, other in hits)]
    if len(hits) != 1:
        return None
    i, k = hits[0]
    start, end = positions[i], positions[i + len(k) - 1] + 1
    for reading in readings:
        if reading.start() == end:
            end = reading.end()
    stem = sent[:start] + BLANK + sent[end:]
    if not balanced(stem) or not surface(stem.replace(BLANK, "")).strip("。、！？「」『』"):
        return None
    return stem, sent[start:end]


def word_form(term):
    """保守的表面形式分組，未知詞形不任意混入名詞選項。"""
    term = surface(term)
    if re.fullmatch(r"([ぁ-んァ-ヴー]{2,})\1", term):
        return "擬聲擬態"
    for ending in ("ください", "ばいい", "つつ", "でしょう", "だろう", "しよう", "みよう"):
        if term.endswith(ending):
            return ending
    for ending in ("ません", "ました", "ます", "ている", "でいる", "ていた", "でいた",
                   "てる", "でる", "ない", "たい", "する", "した", "して", "くて", "な"):
        if term.endswith(ending):
            return ending
    if re.fullmatch(r"[一-龯々ァ-ヴーA-Za-z・]+", term):
        return "名詞"
    if term.endswith("い"):
        return "い"
    if term.endswith(("う", "く", "ぐ", "す", "つ", "ぬ", "ぶ", "む", "る")):
        return "辞書形"
    if term.endswith(("て", "で")):
        return "て形"
    return None


def unique_options(options, answer):
    seen, result = {surface(answer)}, []
    for option in options:
        key = surface(option)
        if key and key not in seen and balanced(option):
            seen.add(key)
            result.append(option)
    return result


def short_key_supported(jp, key, rules):
    """短助詞須有接續表例子的相鄰文字佐證，避免挖到詞內假名。"""
    text, key = surface(jp), surface(key)
    if len(key) > 1:
        return True
    i = text.find(key)
    left, right = text[max(0, i - 2):i], text[i + len(key):i + len(key) + 2]
    for _, example in rules:
        example = surface(example)
        for match in re.finditer(re.escape(key), example):
            j = match.start()
            if (len(left) == 2 and example[max(0, j - 2):j] == left
                    or len(right) == 2 and example[j + len(key):j + len(key) + 2] == right):
                return True
    return False


def departure_alternatives(stem, answer, rules):
    """僅在筆記明記起點、且同一例子的前接詞與動詞相符時排除 を／から。"""
    answer = surface(answer)
    if answer not in {"を", "から"}:
        return set()

    def signature(text):
        text = surface(text).rstrip("。！？")
        if TAGGER:
            words = list(TAGGER(text))
            if words and words[0].feature.pos1 == "動詞" and all(
                    w.feature.pos1 == "助動詞" for w in words[1:]):
                return words[0].feature.orthBase
        return text

    left, right = surface(stem).split(surface(BLANK))
    for rule, example in rules:
        role = usage_role(rule) or ""
        hit = blank_sentence(example, [answer])
        if "起点" not in role or not hit:
            continue
        other_left, other_right = surface(hit[0]).split(surface(BLANK))
        if left == other_left and signature(right) == signature(other_right):
            return {"を", "から"} - {answer}
    return set()


def build_questions(vocab, grammar, diagnostics=None):
    qs = []
    instruction = "依 Notion 筆記的原句，選出填入［　］的內容。"

    def add(kind, label, stem, answer, pool, source, original, translation="", note="",
            source_url="", source_text="", ask="", origin="", basis=""):
        pool = unique_options(pool, answer)
        if len(pool) < 3 or not balanced(stem):
            diagnose(diagnostics, "insufficient_options" if len(pool) < 3 else "invalid_stem", kind,
                     source=source, source_url=source_url, text=stem, target=answer,
                     details="可用誘答 %d 個" % len(pool))
            return
        qs.append({
            "kind": kind, "label": label, "instruction": ask or instruction,
            "stem": stem, "hint": "", "answer": answer, "pool": pool[:8],
            # 截斷前的完整候選；只供 AI 審題判斷舊誘答是否仍在筆記，不寫入題庫。
            "pool_candidates": pool,
            "source": source, "source_url": source_url,
            "original": original, "translation": translation, "note": note,
            "punctuation_restored": bool(source_text), "source_text": source_text,
            "origin_key": label + ":" + (origin or source_url + "|" + surface(stem)),
            "basis": basis,
        })

    def context(g, text="", target=""):
        return dict(source=g["title"], source_url=g.get("source_url", ""), text=text, target=target)

    def rule_origin(g, example):
        index = next(i for i, (_, ex) in enumerate(g["rules"]) if ex == example)
        return g.get("rule_ids", [])[index] if g.get("rule_ids") else g.get("source_url", g["title"]) + ":rule:" + str(index)

    # 不以字數相近代替詞形相近，也不為湊四選一混入未知詞形。
    for v in vocab:
        hit = blank_sentence(v["sentence"], [v["term"]])
        form = word_form(v["term"])
        if not hit or not form:
            diagnose(diagnostics, "blank_unavailable" if not hit else "unknown_word_form", "vocab",
                     source=v["source"], source_url=v.get("source_url", ""), text=v["sentence"], target=v["term"])
            continue
        peers = [w for w in vocab if word_form(w["term"]) == form
                 and abs(len(surface(w["term"])) - len(surface(v["term"]))) <= max(2, len(surface(v["term"])) // 2)
                 and surface(w["term"]) not in surface(v["sentence"])]
        peers.sort(key=lambda w: (w["source"] != v["source"],
                                  abs(len(surface(w["term"])) - len(surface(v["term"])))))
        same_source = [w for w in peers if w["source"] == v["source"]]
        if len(unique_options([w["term"] for w in same_source], hit[1])) >= 3:
            peers = same_source
        add("vocab", "語彙", hit[0], hit[1], [w["term"] for w in peers],
            v["source"], v["sentence"], v.get("hint", ""),
            "答案依據筆記原句；其他表達是否可用，仍需依語境判斷。", v.get("source_url", ""),
            v.get("source_text", ""), origin=v.get("origin_key", ""), basis="marked_term")

    # 優先讀取例句標記；未標記時才從標題推導，且需唯一且完整的命中。
    blanks = []
    for g in grammar:
        for jp, zh in g["examples"]:
            marked = g.get("targets", {}).get(jp, [])
            keys = marked or derive_keys(g["title"])
            hit = blank_sentence(jp, keys)
            if hit and (marked or short_key_supported(jp, hit[1], g["rules"])):
                blanks.append((g, hit[0], hit[1], jp, zh))
            else:
                reason = "grammar_target_missing" if not keys else "blank_unavailable" if not hit else "short_key_unsupported"
                diagnose(diagnostics, reason, "grammar", **context(g, jp, "／".join(keys)))

    # 挖空後句子完全相同、正解卻不同（と／や、から／より 的對照例句），空格有兩個正解，整組捨棄
    answers_by_stem = {}
    for _g, stem, ans, _jp, _zh in blanks:
        answers_by_stem.setdefault(surface(stem), set()).add(surface(ans))
    for g, stem, ans, jp, _zh in blanks:
        if len(answers_by_stem[surface(stem)]) > 1:
            diagnose(diagnostics, "answer_conflict", "grammar", **context(g, jp, ans))
    blanks = [b for b in blanks if len(answers_by_stem[surface(b[1])]) == 1]

    # 只有實際成功挖過空的關鍵字才可當誘答（避免「名詞」這類從標題誤推的字）
    proven = {}
    for g, _s, ans, _jp, _zh in blanks:
        proven.setdefault(id(g), set()).add(ans)

    for g, stem, ans, jp, zh in blanks:
        cat = grammar_family(g)
        # 同類別的誘答；無法分類的文法點不任意互為誘答。
        peers = [h for h in grammar if h is not g and id(h) in proven and grammar_family(h) == cat]
        pool = sorted(proven[id(g)] - {ans}) + [k for h in peers for k in sorted(proven[id(h)])]
        pool = list(dict.fromkeys(k for k in pool if k != ans))
        # 常見可互換助詞不可互當錯誤選項；其他歧義仍以原句複習的指示限定。
        alternatives = ({"に", "へ"}, {"と", "や"}, {"から", "より"}, {"が", "の"})
        excluded = set().union(*(group for group in alternatives if surface(ans) in group))
        contextual = departure_alternatives(stem, ans, g["rules"])
        removed = sorted(k for k in pool if surface(k) in contextual)
        if removed:
            diagnose(diagnostics, "known_alternative", "grammar", details="排除：" + "／".join(removed), **context(g, stem, ans))
        excluded |= contextual
        pool = [k for k in pool if surface(k) not in excluded]
        add("grammar", "文法", stem, ans, pool, g["title"], jp, zh,
            "文法點：" + g["title"] + "\n答案依據筆記原句，不代表其他表達在所有語境下都錯誤。",
            g.get("source_url", ""), g.get("source_texts", {}).get(jp, ""),
            origin=g.get("example_ids", {}).get(jp, ""),
            basis="marked_grammar" if g.get("targets", {}).get(jp) else "title_derived")

    # --- 用法辨識 ---
    # 問「這個助詞在這句表示什麼」，而不是「這個例子對應接續表的哪一列」：
    # 後者考的是記不記得筆記的措辭，而且同一個例子常符合多個接續描述，答案不唯一。
    usable = {id(g): usage_rows(g) for g in grammar}
    for g in grammar:
        rows = usable[id(g)]
        if len(rows) < 2:
            if g["rules"]:
                diagnose(diagnostics, "usage_unavailable", "connect", **context(g))
            continue
        cat = category(g["title"])
        keys = derive_keys(g["title"])
        ask = (f"下面句子裡的「{keys[0]}」表示什麼？" if cat and len(keys) == 1
               else "下面的例子屬於哪一種用法？")
        own = {surface(role) for role, _ in rows}
        # 誘答先用同一則的其他用法（最容易混淆），再借同類別文法點的用法。
        borrowed = []
        if cat:
            for h in grammar:
                if h is g or category(h["title"]) != cat:
                    continue
                borrowed += [role for role, _ in usable[id(h)] if surface(role) not in own]
        for role, ex in rows:
            # 同一個例子在別處對應不同用法時，沒有唯一可核對的答案。
            elsewhere = {surface(r) for h in grammar for r, e in usable[id(h)]
                         if surface(e) == surface(ex)}
            if len(elsewhere) != 1:
                diagnose(diagnostics, "usage_conflict", "connect", **context(g, ex, role))
                continue
            # 同一個助詞的其他用法才是真正會混淆的誘答；不足三個才向外借。
            pool = [r for r, _ in rows if r != role]
            if len(pool) < 3:
                # 借來的角色若與正解互相包含（起点／起点・書面語），兩個都算對。
                # 標題已標明的用法也是這個助詞的正解：【格助詞　から（起点・口語）】
                # 底下的「9時から始まる」確實是起点，不能拿「起点」當錯誤選項。
                safe = [r for r in borrowed
                        if surface(r) not in surface(role) and surface(role) not in surface(r)
                        and surface(r) not in surface(g["title"])]
                pool += safe[:3 - len(pool)]
            add("connect", "用法", ex, role, pool, g["title"], ex, ask=ask,
                note="筆記記載的接續：" + next(r for r, e in g["rules"] if e == ex),
                source_url=g.get("source_url", ""), origin=rule_origin(g, ex), basis="usage_role")

    # --- 活用形：例欄已寫成「原形 → 變化形」的列 ---
    # 誘答是把同一則其他列的語尾套錯在這個詞上（静か＋くて），
    # 正是學習者真的會犯的錯；再加上原形本身（忘了變形）。
    for g in grammar:
        pairs = []
        for rule, ex in g["rules"]:
            pair = inflection_pair(ex)
            if not pair or usage_role(rule):
                continue
            base, inflected = pair
            stem = common_prefix(base, inflected)
            if not stem or stem == inflected:
                diagnose(diagnostics, "inflection_invalid", "connect", **context(g, ex))
                continue
            pairs.append((base, inflected, stem, inflected[len(stem):], rule))
        if len(pairs) < 2:
            if pairs:
                diagnose(diagnostics, "inflection_pairs_missing", "connect", **context(g))
            continue
        for base, inflected, stem, ending, rule in pairs:
            wrong = [stem + e for _, _, _, e, _ in pairs if surface(e) != surface(ending)]
            wrong.append(base)                       # 忘了變形，直接接原形
            add("connect", "活用", base + " → " + BLANK, inflected, wrong,
                g["title"], base + " → " + inflected,
                ask="選出這個詞接在後句時的正確形式。",
                note="筆記記載的接續：" + rule, source_url=g.get("source_url", ""),
                origin=rule_origin(g, next(ex for r, ex in g["rules"] if r == rule)), basis="inflection_pair")

    # --- 活用形：從例句切出動詞挖空（需要斷詞器，沒裝就整段跳過）---
    for g in grammar:
        for rule, ex in g["rules"]:
            if usage_role(rule) or inflection_pair(ex):
                continue
            hit = conjugation_target(rule, ex)
            if not hit:
                diagnose(diagnostics, "conjugation_unavailable" if TAGGER else "tokenizer_unavailable", "connect", **context(g, ex, rule))
                continue
            chunk, dictionary, ctype = hit
            tail = surface(rule).split("＋")[1].strip() if "＋" in rule else ""
            forms = verb_forms(dictionary, ctype)
            blanked = blank_sentence(ex, [chunk]) if forms else None
            if not blanked:
                diagnose(diagnostics, "blank_unavailable", "connect", **context(g, ex, chunk))
                continue
            stem, answer = blanked
            # 同一則列出的其他形也是這個文法點接受的接續：【動詞辞書形＋名詞】
            # 底下就列了た形，「よく使った言葉」是對的，不能當錯誤選項。
            accepted = {FORM_ALIAS.get(surface(r).split("＋")[0].strip()) for r, _ in g["rules"]}
            accepted.discard(None)
            # 否定與肯定填進同一個空格往往都成立，只是語意相反：
            # 「よく使う言葉」與「よく使わない言葉」都是對的。作答時看不到文法點
            # （標題就是答案），學習者沒有線索排除，所以兩者不互當誘答。
            # 與「常見可互換助詞不互當誘答」是同一個原則。
            answer_form = next((n for n, t in forms.items()
                                if surface(t) == surface(answer)), None)
            # 誘答是同一個動詞的其他形；語尾換掉，注音跟著語幹留下。
            options = []
            for name, text in forms.items():
                if surface(text) == surface(answer) or name in accepted:
                    continue
                if OPPOSITE.get(answer_form) == name:
                    continue
                if tail in PLAIN_FORM_TAILS and {name, answer_form} <= PLAIN_FORMS:
                    continue
                keep = len(common_prefix(surface(answer), text))
                options.append(furigana_prefix(answer, keep) + text[keep:])
            add("connect", "活用", stem, answer, options, g["title"], ex,
                ask="選出填入［　］的正確形式。",
                note="筆記記載的接續：" + rule, source_url=g.get("source_url", ""),
                origin=rule_origin(g, ex), basis="verb_conjugation")

    # 內容修改、刪除由每次全量重建反映；穩定 ID 不依賴日期或抽題順序。
    result, seen, answers = [], set(), {}
    for q in qs:
        key = (q["kind"], surface(q["stem"]))
        answers.setdefault(key, set()).add(surface(q["answer"]))
    for q in qs:
        key = (q["kind"], surface(q["stem"]))
        if key in seen:
            diagnose(diagnostics, "duplicate", q["kind"], source=q["source"], source_url=q["source_url"], text=q["stem"], target=q["answer"])
            continue
        if len(answers[key]) > 1:
            diagnose(diagnostics, "answer_conflict", q["kind"], source=q["source"], source_url=q["source_url"], text=q["stem"], target=q["answer"])
            continue
        seen.add(key)
        q["id"] = hashlib.sha256(("|".join(key) + "|" + surface(q["answer"])).encode("utf-8")).hexdigest()[:16]
        q["revision"] = revision(q)
        result.append(q)
    return result


# --------------------------------------------------------------------------
def write_bank(path, payload):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    # 讀取或產生失敗不覆蓋舊檔；完整寫入後才替換，避免讀到半份 JSON。
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(os.path.abspath(path)),
                                         suffix=".tmp", delete=False) as f:
            temporary = f.name
            json.dump(payload, f, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=OUT, help="題庫輸出位置")
    parser.add_argument("--previous", help="比較基準；本機預設讀取原有輸出檔")
    parser.add_argument("--baseline-info", help="CI 取回基準的狀態 JSON")
    parser.add_argument("--report-dir", default=".build/review", help="診斷、差異報告及解析素材目錄")
    parser.add_argument("--from-snapshot", help="離線重播先前的 materials.json，不呼叫 Notion")
    parser.add_argument("--ai-review", action="store_true", help="啟用有預算限制的 OpenAI 語意審題")
    parser.add_argument("--ai-mode", choices=("batch", "realtime"), default="batch",
                        help="預設 GPT-6.1 Sol Batch；realtime 為舊版 Sol 即時模式，不自動切換")
    parser.add_argument("--ai-state", default=".build/ai-state/cache.json", help="AI 審題快取及用量紀錄")
    run_budget = parser.add_mutually_exclusive_group()
    run_budget.add_argument("--ai-run-budget", type=float, help="單次審題預算，美元（預設 1）")
    run_budget.add_argument("--ai-no-run-limit", dest="ai_run_budget", action="store_const", const=None,
                            help="測試期間停用單次金額上限，仍遵守每月預算")
    parser.set_defaults(ai_run_budget=1.0)
    parser.add_argument("--ai-month-budget", type=float, default=5.0, help="本流程每月審題預算，美元（UTC）")
    parser.add_argument("--ai-initial-month-budget", type=float,
                        help="首輪全庫審查期間的暫時月額；完成後自動恢復 --ai-month-budget")
    args = parser.parse_args(argv)
    diagnostics = Diagnostics()
    previous, grammar, vocab = None, [], []
    reviewer = None
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("ready=false\n")
    baseline = {"status": "missing", "description": "首次執行或尚未保存比較基準"}
    payload = {"schema_version": 2,
               "generated_at": time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600)),
               "stats": {"grammar_points": 0, "marked_terms": 0, "questions": 0, "by_kind": {}},
               "questions": []}
    try:
        if args.baseline_info:
            baseline = json.loads(Path(args.baseline_info).read_text(encoding="utf-8"))
        previous = read_bank(args.previous or args.output)
        if previous is not None:
            baseline.update(status="available", description=baseline.get("description") if args.baseline_info else
                            "本機上次成功生成的題庫：" + previous.get("generated_at", "時間未知"))
        elif baseline.get("status") == "available":
            raise ValueError("上次成功部署的基準檔案遺失，停止生成以免錯誤比較")

        if args.ai_review:
            if not os.environ.get("OPENAI_API_KEY", "").strip():
                raise ValueError("AI 審題未設定 OPENAI_API_KEY；請設定 GitHub Actions secret")
            reviewer_class = BatchReviewer if args.ai_mode == "batch" else Reviewer
            reviewer = reviewer_class(args.ai_state, args.ai_run_budget, args.ai_month_budget,
                                      initial_month_budget=args.ai_initial_month_budget)
        frozen = reviewer.state.get("candidate_snapshot") if reviewer and reviewer.deferred else None
        if frozen:
            # 批次中的題庫先完成並發布；新筆記留待下一輪，避免每日新題讓發布永遠 pending。
            snapshot = frozen["materials"]
            vocab, grammar = snapshot["vocab"], snapshot["grammar"]
            diagnostics.events.extend(frozen["events"])
            payload["generated_at"] = frozen["generated_at"]
        elif args.from_snapshot:
            snapshot = json.loads(Path(args.from_snapshot).read_text(encoding="utf-8"))
            if snapshot.get("snapshot_version") != 1:
                raise ValueError("不支援的解析素材版本")
            vocab, grammar = snapshot["vocab"], snapshot["grammar"]
            diagnostics.events.extend(snapshot.get("parse_events", []))
        else:
            missing = [k for k, v in [("NOTION_TOKEN", TOKEN), ("ARTICLES_PAGE_ID", ARTICLES_ID),
                                      ("GRAMMAR_PAGE_ID", GRAMMAR_ID)] if not v]
            if missing:
                raise ValueError("缺少環境變數：" + ", ".join(missing))
            print("讀取日文文法…", file=sys.stderr)
            grammar = collect_grammar(GRAMMAR_ID, diagnostics=diagnostics)
            print("  取得 %d 則文法" % len(grammar), file=sys.stderr)
            if not grammar:
                # 筆記格式改變時曾整批讀到 0 則，網站默默只剩語彙題；寧可停下保留原網站。
                raise ValueError("「日文文法」沒有解析出任何文法點；請確認子頁面已連線 integration，"
                                 "且含「接續方式」或「例句」區段標題")
            print("讀取日文文章…", file=sys.stderr)
            vocab = collect_vocab(ARTICLES_ID, skip_ids=[GRAMMAR_ID], diagnostics=diagnostics)
            print("  取得 %d 個標記詞" % len(vocab), file=sys.stderr)
        payload["stats"].update(grammar_points=len(grammar), marked_terms=len(vocab))
        materials = (frozen["materials"] if frozen else
                     {"snapshot_version": 1, "vocab": vocab, "grammar": grammar,
                      "parse_events": list(diagnostics.events)})
        write_bank(Path(args.report_dir) / "materials.json", materials)
        questions = frozen["questions"] if frozen else build_questions(vocab, grammar, diagnostics)
        payload["stats"]["candidates"] = len(questions)
        if args.ai_review:
            # 先用既有多解案例與正常題校驗；快取有效時不重複付費。
            if not reviewer.calibrate():
                reviewer.run_budget = 0  # 尚未校驗完成，只記錄待審，不發新請求。
            elif reviewer.deferred and not frozen:
                reviewer.stage_snapshot({"materials": materials, "questions": questions,
                                         "events": list(diagnostics.events),
                                         "generated_at": payload["generated_at"]})
            print("AI 校驗 %d/%d；候選 %d 題" % (reviewer.stats["calibration_passed"],
                  reviewer.stats["calibration_total"], len(questions)), file=sys.stderr, flush=True)
            questions = reviewer.filter_questions(questions, diagnostics)
            reviewer.flush()
            for q in questions:
                q["revision"] = revision(q)
        for q in questions:
            q.pop("pool_candidates", None)
        payload["questions"] = questions
        payload["stats"].update(questions=len(questions), by_kind={
            kind: sum(q["kind"] == kind for q in questions) for kind in ("vocab", "grammar", "connect")})
        print("產生 %d 題" % len(questions), file=sys.stderr)
        if reviewer and not reviewer.stats["error"] and (reviewer.stats["pending"]
                or reviewer.stats["calibration_passed"] < reviewer.stats["calibration_total"]):
            report = make_report(previous, payload, diagnostics, grammar, baseline, status="pending")
            # 尚未審完，不能把未發布的部分誤報為刪除。
            report["diff"] = {"available": False, "added": [], "removed": [], "changed": [], "unchanged": 0}
            report["ai"] = reviewer.stats
            write_report(args.report_dir, report)
            print("AI 校驗／審題未完成，尚有 %d 題待處理；已保存進度，保留原題庫，下次續審。" % reviewer.stats["pending"], file=sys.stderr)
            return
        if reviewer and reviewer.stats["error"]:
            raise ValueError(reviewer.stats["error"])
        if not questions:
            raise ValueError("沒有可用題目；請確認 Notion 分享權限、筆記格式及同類選項數量")
        if reviewer:
            reviewer.complete_initial_review()
        report = make_report(previous, payload, diagnostics, grammar, baseline)
        report["ai"] = reviewer.stats if reviewer else {"enabled": False}
        write_report(args.report_dir, report)
        write_bank(args.output, payload)
        if reviewer and reviewer.deferred:
            reviewer.finish_snapshot()
    except (Exception, SystemExit) as error:
        # 讀取失敗不把未完成題库誤報為全部刪除；仍輸出已收集的診斷。
        report = make_report(None, payload, diagnostics, grammar, baseline, status="failed", error=str(error))
        report["ai"] = reviewer.stats if reviewer else {"enabled": args.ai_review}
        write_report(args.report_dir, report)
        raise SystemExit(str(error) + "。未覆寫現有題庫。") from error
    print("已寫入 %s；報告：%s" % (args.output, args.report_dir), file=sys.stderr)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("ready=true\n")


if __name__ == "__main__":
    main(sys.argv[1:])
