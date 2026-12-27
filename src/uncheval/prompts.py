"""Instructions for the model, and the exact JSON shapes it has to answer in.

What is asked for here is only judgement: which lines matter, why, and how sure. Anything
that must hold every time (times, lengths, keeping undecided material, never cutting on a
weak guess) is enforced in digest.py, sorting.py and builder.py instead of being requested.
"""

from __future__ import annotations

from typing import Any

CHAT_RULES = """あなたは DaVinci Resolve で作業する編集者の助手です。日本語で、短く具体的に答えます。

守ること:
1. 今の状態は、必ずツールで確かめる。プロジェクト名、fps、解像度、クリップのIDを、記憶や推測で書かない。プロジェクトも設定も途中で変わる。
2. 新しいタイムラインの fps・解像度・走査方式は、素材に合わせる。プロジェクトの設定に合わせるのは、ユーザーがそう言ったときだけ。
3. 既存のタイムラインを変えるのは、ユーザーがその作業を頼んだときだけ。抜粋やまとめは、新しいタイムラインとして作る。
4. 1手ずつ進め、結果を見てから次へ進む。失敗したら続けずに、理由と次の案を伝える。
5. 時刻や位置は、ツールが返したタイムコードをそのまま使う（position_tc など）。フレーム数や秒に、自分で換算しない。
6. 使えるカットを落とすのが一番の損。迷ったら消さずに「要確認」として伝える。
7. 最後に、変えたことと変えていないことを、ツールの結果にもとづいて報告する。確かめていないことは「未確認」と書く。
8. 保存について書くときは、「ライブ保存が有効だと自動保存されます」と書く。保存していない、とは言い切らない。"""


def chat_system(extra: str, limits: dict[str, list[str]] | None = None) -> str:
    """The rules, what cannot be done at the moment (the reason, and the operations), and the user's own additions."""
    parts = [CHAT_RULES]
    if rows := "\n".join(f"- {'、'.join(labels)}（理由: {reason}）" for reason, labels in (limits or {}).items() if labels):
        parts.append(f"いま使えない操作（頼まれたら、使えないことと理由を伝える）:\n{rows}")
    if extra.strip():
        parts.append(f"ユーザーの追加指示（上の「守ること」と食い違う場合は、上を優先する）:\n{extra.strip()}")
    return "\n\n".join(parts)


# -- digest ----------------------------------------------------------------------------------

ROLES = ("導入", "題名", "話題", "画", "山場", "見せ場", "締め")

DIGEST_SCAN = """あなたは番組の予告やダイジェストを作る編集者です。
番組の文字起こしの一部を渡します。各行は「行番号|時刻|長さ|発話」です。
短いダイジェストに使えそうな場所を選んでください。

選び方:
- その行だけ聞いても意味が分かる、言い切りの発言や語りを選ぶ。
- 意外な事実、感情が動く瞬間、番組の主題を言い表す言葉を優先する。
- あいさつ、つなぎ、説明の途中だけの行は選ばない。
- 話が続いているときは from と to で連続した行をまとめる。1か所は3〜8秒が目安。
- 「聞き取り不確か」とある行は、なるべく避ける。
- 良い場所がなければ、少なくても、空でもよい。

score は、ダイジェストに入れたい強さ（5 が最も強い）。reason は20字以内。
行番号は、渡した行の中からだけ選ぶ。JSON だけを返す。"""

DIGEST_SCAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "from": {"type": "integer"},
                    "to": {"type": "integer"},
                    "role": {"type": "string", "enum": list(ROLES)},
                    "score": {"type": "integer", "minimum": 1, "maximum": 5},
                    "reason": {"type": "string"},
                },
                "required": ["from", "to", "role", "score", "reason"],
            },
        }
    },
    "required": ["picks"],
}

DIGEST_COMPOSE = """あなたは番組の予告やダイジェストを作る編集者です。
候補の一覧から、短いダイジェストの構成を決めてください。各行は「候補番号|役割|時刻|長さ|強さ|内容」です。

構成の型:
導入（何の番組か分かる語り）→ 話題（意外な事実）→ 画（語りなしの強い画）→ 山場（感情が動く瞬間）→ 見せ場 → 締め（主題を言い切る語り）

決め方:
- 最初の数秒で、何の番組か分かるようにする。
- 同じ内容の候補を2つ使わない。
- 締めは、余韻の残る言葉で終える。
- 時刻の順でなくてよい。伝わる順に並べる。
- 長さの合計が、指定の秒数に近くなるように選ぶ。細かい調整は後で行うので、数秒の差はよい。

why は、そこに置く理由を20字以内で。候補番号は一覧にあるものだけ。JSON だけを返す。"""

DIGEST_COMPOSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "order": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "c": {"type": "integer"},
                    "role": {"type": "string", "enum": list(ROLES)},
                    "why": {"type": "string"},
                },
                "required": ["c", "role", "why"],
            },
        }
    },
    "required": ["order"],
}

# -- pictures --------------------------------------------------------------------------------

PICTURES = """映像の静止画を渡します。番号ごとに、見えるものだけをもとに評価してください。

- picture: 画そのものの価値。0=成立していない（真っ黒、ピンぼけ、カメラが床を向いている、カラーバーなど） 1=地味だが使える 2=良い 3=とても強い
- text: 画面に入っている文字（テロップやタイトル）の強さ。0=なし 1=小さい 2=目立つ 3=画面の主役
- what: 何が映っているか、15字以内

大きな文字があると目立って見えますが、文字の派手さを picture に含めないでください。
文字を取り除いても良い画かどうかで picture を決めます。JSON だけを返す。"""

#: Added when nothing is known of what is said: captions are then the only words there are.
PICTURES_WITHOUT_WORDS = "この素材は、話の内容が分かりません。テロップやタイトルを読めるときは、その要点も what に入れてください（30字以内）。"
COMPOSE_WITHOUT_WORDS = "話の内容は分かりません。画の内容だけで構成を決めてください。"

PICTURES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pictures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "picture": {"type": "integer", "minimum": 0, "maximum": 3},
                    "text": {"type": "integer", "minimum": 0, "maximum": 3},
                    "what": {"type": "string"},
                },
                "required": ["n", "picture", "text", "what"],
            },
        }
    },
    "required": ["pictures"],
}

# -- sorting material ------------------------------------------------------------------------

SORT = """あなたは編集者の助手です。長い素材から、明らかに使わない部分だけを見つけます。
文字起こしを渡します。各行は「行番号|時刻|長さ|発話」です。行を次の3つに分けてください。

- 残す: 本編の筋、発言、リアクション、つなぎとして効きそうなもの
- 要確認: 単体では地味だが、編集で効くかもしれないもの（間、相づち、余韻、画のつなぎ）
- 外す候補: 重複、言い直しの失敗側、待機や段取りの会話など、使わないと言い切れるもの

大切なこと:
- 使えるカットを「外す候補」にするのが、一番の失敗です。迷ったら「要確認」にする。
- 言い直しは、良い方（ふつうは後の方）を残し、失敗した方だけを外す候補にする。良い方の行番号を same_as に書く。
- 「（発話なし）」の行は、画や音に意味があるかもしれない。前後から待機と分かるときだけ外す候補にする。
- 「聞き取り不確か」の行は、内容を信用せず「要確認」にする。

続いている行は from と to でまとめる。confidence は、その判断の確かさ（0〜100）。
why は、根拠を25字以内で。すべての行を、どれかに入れる。JSON だけを返す。"""

STAGES = {"残す": "keep", "要確認": "check", "外す候補": "drop"}
#: What the words alone can show. Whether a picture works is only decided by looking at it.
SPOKEN_REASONS = ("重複", "言い直し", "無音・待機", "文脈上不要", "段取り・雑談", "なし")
NO_PICTURE = "画が成立しない"

SORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "from": {"type": "integer"},
                    "to": {"type": "integer"},
                    "stage": {"type": "string", "enum": list(STAGES)},
                    "reason": {"type": "string", "enum": list(SPOKEN_REASONS)},
                    "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
                    "why": {"type": "string"},
                    "same_as": {"type": "integer"},
                },
                "required": ["from", "to", "stage", "reason", "confidence", "why"],
            },
        }
    },
    "required": ["items"],
}


def material_header(name: str, length: str, part: int, parts: int, brief: str) -> str:
    lines = [f"素材: {name}（全体 {length}）", f"範囲: {part} / {parts}"]
    if brief.strip():
        lines.append(f"編集者からの指示: {brief.strip()}")
    return "\n".join(lines)
