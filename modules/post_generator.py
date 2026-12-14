"""사진 분석 + 사용자 입력 + 스타일 가이드로 블로그 초안을 생성한다(Claude Opus).

출력: 제목 후보 3개, 메타디스크립션, 본문(섹션별, [사진N]/[영상N] 자리표시), 해시태그,
추천 핵심 키워드, 사진/영상 배치안, 확인 필요 정보.
핵심 키워드가 비어 있으면 상품 링크/메모/사진을 바탕으로 SEO 키워드를 직접 제안한다.
필수 삽입 링크는 본문에 반드시 자연스럽게 넣는다.
"""

from __future__ import annotations

import re

import config
from modules import naeo_audit
from modules.freshness import freshness_rule
from modules.image_analyzer import analysis_summary_for_writer
from modules.llm import call_json, cached_system_block
from modules.style_profiler import profile_to_prompt
from prompts.post_structures import get_structure
from prompts.style_rules import STYLE_RULES
from prompts.edit_lessons import EDIT_LESSONS
from prompts.geo_structure import GEO_STRUCTURE
from prompts.naeo_rules import NAEO_RULES
from prompts.table_rules import TABLE_RULES
from prompts.title_rules import TITLE_RULES
from prompts.safety_rules import SAFETY_RULES

_POST_SCHEMA = {
    "type": "object",
    "properties": {
        "suggested_keywords": {"type": "array", "items": {"type": "string"}},
        "title_candidates": {"type": "array", "items": {"type": "string"}},
        "thumbnail_title": {"type": "array", "items": {"type": "string"}},  # 썸네일용 1~2줄(줄당 짧게)
        # 썸네일 문구 후보 3개. 각 후보 = 1~2줄(줄당 짧게). 사용자가 앱에서 고르거나 직접 수정.
        "thumbnail_title_options": {
            "type": "array",
            "items": {"type": "array", "items": {"type": "string"}},
        },
        "subheadings": {"type": "array", "items": {"type": "string"}},  # 본문에 쓴 소제목들(본문과 글자까지 동일)
        "meta_description": {"type": "string"},
        "body": {"type": "string"},  # 소제목+본문. 사진=[사진N], 영상=[영상N] 표기
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "photo_placement": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "photo_number": {"type": "integer"},
                    "section": {"type": "string"},
                    "caption": {"type": "string"},  # 2026-09-27: 항상 빈 문자열("")로 둔다(캡션 생략)
                },
                "required": ["photo_number", "section", "caption"],
                "additionalProperties": False,
            },
        },
        "video_placement": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "video_number": {"type": "integer"},
                    "section": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["video_number", "section", "note"],
                "additionalProperties": False,
            },
        },
        "confirm_needed": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["item", "note"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "suggested_keywords",
        "title_candidates",
        "thumbnail_title",
        "thumbnail_title_options",
        "subheadings",
        "meta_description",
        "body",
        "hashtags",
        "photo_placement",
        "video_placement",
        "confirm_needed",
    ],
    "additionalProperties": False,
}


_MEDIA_MARKER_RE = re.compile(r"\[(?:사진|영상)\s*\d+\]")

_EXPAND_SCHEMA = {
    "type": "object",
    "properties": {"body": {"type": "string"}},
    "required": ["body"],
    "additionalProperties": False,
}


def _visible_len(body: str) -> int:
    """네이버 '공백 포함' 글자수에 맞춘 본문 길이.

    - [사진N]/[영상N] 자리표시는 이미지가 되어 글자수에 안 들어가므로 제거.
    - 네이버 글자수는 공백은 세지만 줄바꿈은 세지 않는다. 비비 글은 줄바꿈이 아주 많아
      줄바꿈을 세면 실제보다 크게 부풀어 목표 미달인데도 통과된다 → 줄바꿈 제외하고 센다.
    """
    t = _MEDIA_MARKER_RE.sub("", body or "")
    return len(t.replace("\n", "").replace("\r", ""))


def _content_len(body: str) -> int:
    """공백 제외 글자수(사용자 목표 기준). [사진N]/[영상N] 자리표시·표 마크업·모든 공백을 뺀 순수 글자 수."""
    t = _MEDIA_MARKER_RE.sub("", body or "")
    t = t.replace("[표]", "").replace("[/표]", "").replace("|", "")
    return len("".join(t.split()))


# '비밀댓글로 남겨주시면 답해드릴게요'는 문의 안내라 남긴다.
_COMMENT_LINE_RE = re.compile(r"(?<!비밀)(?<!비밀 )(댓글로\s*(알려|남겨|공유|적어)|댓글\s*(남겨|달아)\s*주)")
_READER_Q_RE = re.compile(r"^여러분(은|도|들은)")


def _strip_comment_bait(body: str) -> str:
    """마무리의 댓글 유도 질문을 지운다(2026-12-14 비비 지시: 너무 어색하다).

    프롬프트로 막아도 새어 나올 때를 대비한 안전망. 줄 단위로 '여러분은 ~?' 질문(물음표가 나오는 줄까지)과
    '댓글로 알려주세요' 줄만 지우고, 같은 문단의 다른 줄(다음 글 예고 등)은 남긴다. 인용구·표 안은 건드리지 않는다.
    """
    out: list[str] = []
    in_q = 0  # 질문이 여러 줄에 걸칠 때 남은 허용 줄 수
    for ln in (body or "").split("\n"):
        t = ln.strip()
        if "[인용]" in t or "|" in t or t.startswith("["):
            in_q = 0
            out.append(ln)
            continue
        if in_q:
            in_q = 0 if ("?" in t or not t) else in_q - 1
            if t:
                continue
        if _READER_Q_RE.match(t):
            in_q = 0 if "?" in t else 3
            continue
        if _COMMENT_LINE_RE.search(t):
            continue
        out.append(ln)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return text if text.strip() else body


def _expand_body(system: str | list, current_body: str, target: int, actual: int) -> str:
    """짧게 나온 본문을 목표 글자수 이상으로 늘린다(주제·사실·사진배치 유지)."""
    instruction = (
        f"아래는 네가 방금 쓴 블로그 초안 본문이다. 현재 공백 제외 약 {actual}자로 "
        f"목표({target}자)에 크게 못 미친다. 같은 주제·사실·톤·구성을 유지하되, "
        "각 섹션의 경험·과정·디테일·감상을 더 구체적으로 풀어써서 "
        f"공백 제외 최소 {target}자 이상으로 늘려라.\n"
        "- [사진N]·[영상N] 자리표시는 개수와 순서를 그대로 유지하라(지우거나 새로 만들지 마라).\n"
        "- 기존 소제목은 그대로 두고 새 소제목은 만들지 마라.\n"
        "- 없는 사실을 지어내지 말고, 같은 말 반복·의미 없는 늘리기도 금지.\n"
        "- 사진에 보이는 것(인테리어·소품·간판 글자·그릇·색)을 묘사하는 문장으로 늘리지 마라. 맛·느낌·이유·"
        "과정처럼 사진으로 알 수 없는 것만 더하고, 더할 게 없으면 목표에 못 미쳐도 그대로 돌려줘라.\n"
        "- 불릿/기호 없이 짧은 문장을 줄바꿈으로 이어가는 비비 문체를 유지하라.\n"
        "- body 만 다시 써서 반환하라(늘어난 전체 본문).\n\n"
        f"[현재 초안 본문]\n{current_body}"
    )
    # 확장(늘리기)은 창작보다 부풀리기라 Opus까지 필요 없음 → Sonnet으로 속도 확보.
    result = call_json(
        model=config.VISION_MODEL,
        system=system,
        content=[{"type": "text", "text": instruction}],
        schema=_EXPAND_SCHEMA,
        max_tokens=16000,
    )
    return result.get("body") or current_body


def _format_optional(fields: dict) -> str:
    labels = {
        "title_hint": "제목 후보",
        "must_include": "꼭 넣고 싶은 문장",
        "place_name": "방문 장소명",
        "product_name": "제품명",
        "brand": "브랜드명",
        "price": "가격",
        "location": "위치",
        "parking": "주차 정보",
        "reservation": "예약 정보",
        "pros": "좋았던 점",
        "cons": "아쉬웠던 점",
        "audience": "추천 대상",
    }
    lines = []
    for key, label in labels.items():
        val = (fields.get(key) or "").strip()
        if val:
            lines.append(f"- {label}: {val}")
    return "\n".join(lines) if lines else "(추가 입력 없음)"


def generate_post(
    *,
    structure_key: str,
    keyword: str = "",
    product_link: str = "",
    required_links: list[str] | None = None,
    memo: str,
    length: int,
    photo_style: str,
    optional_fields: dict,
    style_guide: dict,
    image_analysis: dict,
    video_count: int = 0,
    video_desc: str = "",
    guideline: str = "",
    research_notes: str = "",
    benchmark_notes: str = "",
    revision_request: str = "",
    previous_body: str = "",
    is_sponsored: bool = False,
):
    structure = get_structure(structure_key)
    # 제품·협찬 후기는 재료(실제 써본 경험)가 얇다. 1500자를 하한으로 못 박으면 모델이 설명서식
    # 문단(용기 구조·사용량·포장 뒷면)으로 채우고, 그게 AI 티의 주범이다(2026-11-09 포무드: 사용자가
    # 1603자 초안을 995자로 직접 깎았다). 하한을 1000자로 낮추고 재료 없으면 짧게 끝낸다.
    if structure_key == "product" or is_sponsored:
        length = min(length, 1000)
    # 방문·여행 후기도 메모가 두세 줄뿐이면 쓸 이야기가 없다. 그 상태로 1500자를 채우게 하면 사진 분석
    # 결과(벽 색·액자·그릇)를 문장으로 나열한다(2026-12-14 불이아 삼성점: 메모 2줄 → 사진 묘사 2286자).
    elif structure_key in ("restaurant", "travel") and len(re.sub(r"\s", "", memo or "")) < 120:
        length = min(length, 1200)
    required_links = [l.strip() for l in (required_links or []) if l.strip()]
    keyword = (keyword or "").strip()
    product_link = (product_link or "").strip()
    guideline = (guideline or "").strip()
    research_notes = (research_notes or "").strip()
    benchmark_notes = (benchmark_notes or "").strip()
    revision_request = (revision_request or "").strip()
    previous_body = (previous_body or "").strip()

    # 키워드 유무에 따른 SEO 지침
    if keyword:
        keyword_rule = (
            f"핵심 키워드는 '{keyword}'다. 제목과 본문에 자연스럽게 반복하라. "
            "관련 보조 키워드도 suggested_keywords 에 3~5개 함께 제시하라."
        )
    else:
        keyword_rule = (
            "핵심 키워드가 주어지지 않았다. 상품 링크/제품명/메모/사진을 보고 네이버 검색 "
            "노출에 유리한 핵심 키워드를 네가 직접 정하라. 정한 키워드를 제목과 본문에 "
            "자연스럽게 반복하고, suggested_keywords 에 3~5개(가장 중요한 것을 맨 앞에) 제시하라."
        )

    # 링크 삽입 지침
    link_lines = []
    if product_link:
        link_lines.append(f"- 상품 링크(구매/소개 맥락에 넣기): {product_link}")
    for l in required_links:
        link_lines.append(f"- 필수 삽입 링크: {l}")
    if link_lines:
        link_rule = (
            "[본문에 반드시 넣을 링크]\n"
            + "\n".join(link_lines)
            + "\n각 링크는 흐름상 가장 자연스러운 위치에, 짧은 안내 문장과 함께 한 줄에 "
            "URL 그대로 넣어라(네이버에 붙여넣으면 링크로 인식됨). 억지로 광고처럼 쓰지 마라."
        )
    else:
        link_rule = "[링크] 본문에 넣을 링크는 없다."

    # 영상 지침
    if video_count > 0:
        vdesc = f" 영상 설명: {video_desc.strip()}" if video_desc.strip() else ""
        video_rule = (
            f"[영상] 첨부된 영상이 {video_count}개 있다.{vdesc} "
            "본문 흐름상 적절한 위치(보통 도입부 또는 핵심 장면)에 [영상1] 형식으로 배치하고, "
            "video_placement 에 각 영상의 섹션과 간단한 설명을 넣어라. "
            "영상 내용을 직접 보지 못했으니 단정하지 말고 자연스럽게 '영상으로 담아봤어요' 정도로."
        )
    else:
        video_rule = "[영상] 첨부된 영상은 없다. video_placement 는 빈 배열로 두어라."

    brand_rule = (
        "[브랜드·제품명 — 매우 중요]\n"
        "제품/물건을 소개하는 글이면, 두루뭉술한 일반명사(예: '목욕 장난감 보관함')로 쓰지 말고 "
        "반드시 '브랜드+제품명'(예: '코지 목욕 장난감 보관함')을 끌어와 제목·큰 제목(본문 첫 줄)"
        "·썸네일 제목·본문에 자연스럽게 반복하라. "
        "브랜드/제품명은 (1) 아래 추가 입력의 제품명/브랜드, (2) 상품 링크에 드러난 브랜드, "
        "(3) 사진 속 패키지·로고·라벨에 보이는 브랜드 표기에서 가져온다. "
        "확실치 않으면 사진/메모에서 보이는 표기를 그대로 쓰고, 전혀 알 수 없을 때만 일반명사를 쓴다."
    )

    # 협찬 가이드라인/제품 설명서(파일 추출 + 직접 입력) — 있으면 최우선 참고 규칙으로 주입
    if guideline:
        guideline_rule = (
            "\n\n[협찬 가이드라인 / 제품 설명서 — 최우선 참고. 이 내용이 아래 기본값·SEO 규칙과 충돌하면 이 내용을 따른다]\n"
            "아래는 광고주 가이드라인이거나 제품 설명서/스펙 자료다(둘이 섞여 있을 수도 있다). 성격에 맞게 지켜라:\n"
            "- (제품 설명서·스펙이면) 제품명·브랜드·핵심 사양/기능/성분/사용법·주의사항을 정확히 반영하되, "
            "스펙을 그대로 나열하지 말고 비비의 실사용 경험 톤으로 자연스럽게 녹여라. 자료에 없는 기능·수치를 지어내지 마라.\n"
            "- (가이드라인이면) '필수 키워드'는 제목과 본문에 그대로 넣고, 지정 횟수(명시 없으면 각 3회 이상) 반복하라.\n"
            "- 가이드에 '필수 해시태그' 목록이 있으면 그 해시태그들을 hashtags 에 그대로(#기호 없이 단어만) 넣어라. "
            "이 경우 10개 제한을 무시하고 가이드의 필수 목록을 우선한다.\n"
            "- 제목 글자수(예: 띄어쓰기 제외 30자 이내)·본문 글자수 등 수치 제한이 있으면 그 제한을 반드시 지켜라.\n"
            "- '공정위 문구/쇼핑커넥트 문구를 최상단에' 요구하면 본문 맨 위 첫 줄(별도 문단)에 그 문구를 넣어라.\n"
            "- 금지사항(타사 제품 노출 금지, 타사 비교 금지 등)을 절대 어기지 마라.\n"
            "- 가이드가 지정한 '필수 삽입 사진/영상'이 사진 분석 결과에 안 보이면 confirm_needed 로 사용자에게 알려라.\n"
            "- 제품 특장점·소구 포인트는 광고처럼 복붙하지 말고 비비의 실사용 경험 톤으로 자연스럽게 녹여라.\n"
            "- 가이드가 요구하는 삽입 링크(쇼핑커넥트 등)가 있으면 본문에 자연스럽게 배치하라(URL 은 사용자가 확인 필요 시 confirm_needed).\n"
            "\n[가이드라인 원문]\n"
            + guideline
        )
    else:
        guideline_rule = ""

    # 가이드를 하드 제약 체크리스트로 뽑아 시스템·사용자 프롬프트에 재주입하고 작성 뒤 검수한다.
    from modules import guideline_checklist
    checklist = guideline_checklist.extract(guideline) if guideline else {}
    checklist_rule = guideline_checklist.to_prompt(checklist)
    if checklist_rule:
        print(f"  📋 가이드 체크리스트 {checklist_rule.count(chr(10))}항목 추출")
        guideline_rule += "\n\n" + checklist_rule

    # 협찬/제공 여부(폰 입력화면 체크박스) — 가이드라인 텍스트 첨부 여부와 무관하게 독립적으로
    # 받는다. 2026-09-25: 처음엔 guideline 유무로 협찬을 판단했는데, 실제로는 memo만 넣고
    # 가이드라인 없이 쓰는 협찬글이 많아(예: 베르블랑 아기세제) 그 신호가 안 맞았다 — 그래서
    # 협찬 여부를 사용자가 직접 체크하는 별도 필드로 뺐다.
    if is_sponsored:
        sponsor_rule = (
            "\n\n[협찬/제공 받은 글]\n"
            "**'아쉬웠던 점/별로인 점'은 쓰지 마라.** 기본 구조에 '좋았던 점 / 아쉬웠던 점' "
            "섹션이 있어도 이 글에서는 아쉬운 점 없이 좋았던 점만 정리하는 섹션으로 바꿔 써라"
            "(소제목도 '좋았던 점'류로). 단점을 감추려고 거짓으로 칭찬하지 말고, 실제 장점 "
            "중에서 진짜였던 것만 자연스럽게 정리하라.\n"
        )
    else:
        sponsor_rule = ""

    # 웹 리서치로 확인한 사실 — 있으면 본문에 정확히 녹이도록 주입(정보 밀도↑, GPT 대비 약점 보완)
    if research_notes:
        research_rule = (
            "\n\n[웹 리서치로 확인한 사실 — 본문에 정확히 활용하라]\n"
            "아래는 이 글 주제로 웹에서 확인한 사실 정보다. 독자에게 실질적 도움이 되도록 "
            "본문의 알맞은 섹션에 자연스럽게 녹여라(절차·준비물·수치·공식 창구 등). "
            "각 항목의 (출처: ~) 표기는 내부 검증용이니 본문에 절대 옮기지 마라. "
            "단 (1) 여기 없는 사실을 지어내지 말고, (2) 비비의 실경험 톤으로 풀되 정보 자체는 정확히, "
            "(3) 개인 경험(메모)과 충돌하면 메모를 우선하고 일반 정보는 '보통은/일반적으로' 로 구분해 써라.\n"
            "**장소 방문 후기의 매장 위치·영업시간·주차 정보 블록은 이 리서치 결과에 있으면 반드시 "
            "채워 넣어라** — 사진/메모에 없다고 바로 확인 필요로 비우지 말고, 이 [웹 리서치로 확인한 "
            "사실]에 해당 정보가 있는지 먼저 확인하고 써라. 리서치에도 정말 없을 때만 확인 필요로 남겨라.\n"
            + research_notes
        )
    else:
        research_rule = ""

    # 상위노출 벤치마킹 — 경쟁 상위글 구조 분석 + 차별화 포인트. 있으면 SEO 설계도로 주입.
    if benchmark_notes:
        benchmark_rule = (
            "\n\n[상위노출 벤치마킹 — 이 글의 SEO 설계도. 아래 분석을 실제로 반영해 상위글을 이겨라]\n"
            "아래는 이 주제의 네이버 블로그 '상위노출 글'들을 실제로 검색·분석한 결과다. 이대로 설계하라:\n"
            "- [타깃 키워드]를 제목·도입부·소제목·본문에 자연스럽게 반영하라(핵심어 앞배치, 롱테일 병기).\n"
            "- [제목 공식]을 참고해 title_candidates 를 만들되, 상위글을 그대로 베끼지 말고 같은 '공식'을 써라.\n"
            "- [글 구조]의 공통 섹션·순서를 뼈대로 삼되, 비비의 실경험 톤으로 채워라.\n"
            "- [필수 정보요소]는 하나도 빠뜨리지 마라(상위글이 다 담는 정보를 안 담으면 밀린다). "
            "표로 정리하라고 짚은 항목은 실제로 표([표]...[/표])로 넣어라.\n"
            "- [분량대]에 맞춰 충분히 쓰되 의미 없는 늘리기는 금지.\n"
            "- [차별화 기회]가 이 글이 이기는 핵심이다 — 제안된 추가 정보·각도·표를 반드시 본문에 담아 "
            "상위글보다 정보가 더 깊고 실용적이게 만들어라. 단 메모·사진에 없는 개인 경험은 지어내지 말고, "
            "일반 정보는 '보통은/일반적으로'로 구분해 정확히 써라.\n"
            + benchmark_notes
        )
    else:
        benchmark_rule = ""

    # 수정 재생성 — 폰에서 초안 확인 후 넣은 '수정 요청'. 있으면 기존 초안을 토대로
    # 요청만 정확히 반영해 다시 쓰게 한다(최우선). 나머지는 유지.
    if revision_request:
        revision_rule = (
            "\n\n[⚠ 수정 재생성 — 최우선. 이건 새 글이 아니라 '기존 초안'의 수정본이다]\n"
            "아래 [기존 초안]을 토대로 [사용자 수정 요청]을 정확히 반영해 전체 본문을 다시 써라.\n"
            "- 요청한 부분만 바꾸고, 나머지 좋은 내용·구조·정보·문체·분량은 최대한 그대로 유지하라.\n"
            "- 사진 자리 [사진N]·[영상N] 마커와 표는 특별한 요청이 없으면 기존과 같은 개수·위치로 유지.\n"
            "- 요청이 특정 부분(제목·특정 문단·표·톤·특정 정보 등)에 관한 거면 그 부분만 정확히 손대라.\n"
            "- 사용자가 이미 초안을 봤으니, 요청과 무관한 문장을 이유 없이 갈아엎지 마라.\n"
            "- 출력 형식(body, title_candidates, subheadings, hashtags 등)은 평소와 완전히 동일하게.\n"
            f"\n[사용자 수정 요청]\n{revision_request}\n"
            f"\n[기존 초안]\n{previous_body}\n"
        )
    else:
        revision_rule = ""

    # 캐싱용 분리(2026-09-26): 아래 _stable_prefix 는 문체 프로파일이 재분석되기 전까지
    # 글 유형·글감과 무관하게 모든 호출에서 완전히 동일하다(2만자 안팎). cache_control 로
    # 감싸 두 번째 호출부터 캐시 처리되게 한다 — 리서치/벤치마킹/가이드라인처럼 글마다
    # 달라지는 뒷부분은 그대로 매번 새로 보낸다(캐시 대상이 아니다).
    _stable_prefix = (
        STYLE_RULES
        + "\n\n"
        + SAFETY_RULES
        + "\n\n"
        + EDIT_LESSONS
        + "\n\n"
        + GEO_STRUCTURE
        + "\n\n"
        + NAEO_RULES
        + "\n\n"
        + TABLE_RULES
        + "\n\n"
        + TITLE_RULES
        + "\n\n"
        + profile_to_prompt(style_guide)
    )
    system_str = (
        _stable_prefix
        + "\n\n"
        + structure.get("top_expo_rules", "")
        + "\n\n"
        + brand_rule
        + guideline_rule
        + sponsor_rule
        + "\n\n" + freshness_rule()
        + "- 본문의 가격·연도·기간 등 시점 의존 수치는 [웹 리서치로 확인한 사실]에 있는 값만 쓴다. "
        "리서치에 없으면 기억으로 채우지 말고 '정확한 금액은 방문 전 확인'처럼 처리하라. "
        "제목·본문의 연도 표기는 위 오늘 날짜 기준으로 맞춰라.\n"
        + research_rule
        + benchmark_rule
        + revision_rule
        + "\n\n[SEO — 네이버 상위 노출 최적화. SEO 전문가+블로그 컨설턴트로서 반드시 지켜라]\n"
        + keyword_rule
        + "\n- 제목(가장 중요): [세부 차별 키워드] + 핵심 키워드 + [후킹어]를 앞쪽에 배치하라. "
        "네이버 상위노출 글은 공통적으로 제목 앞에 '세부 차별 키워드'를 박는다 — 브랜드·모델명, "
        "제품이면 용량/사이즈/형태(예: 12L·오븐형·집게형·문어발형), 육아 정보면 개월수(예: 15개월), "
        "장소·시즌이면 연도(예: 2026)와 세부 실용질문(예: '물 나오는 시간', '주차 꿀팁'). "
        "후킹어는 사실에 맞는 것 하나만(후기는 직접 쓴 글에만). 길이·숫자·구조는 [제목 규칙] T1~T6을 따른다. 낚시·과장 금지. "
        "**제목에는 가격·금액·'~원'을 절대 쓰지 마라**(본문·표에는 OK, 제목만 금지).\n"
        "- 관련 키워드 2개가 한 세트로 검색되면 제목에 나란히 병기하라(예: '아기 칫솔 유아 칫솔', "
        "'보관함 정리함'). 한 글로 두 검색어에 동시 노출된다.\n"
        "- 도입부(첫 2~3문장)에서 독자의 상황·고민을 특정하라. 상위노출 도입부는 셋 중 하나다 — "
        "(a)페인포인트 공감형('~때문에 늘 골치였어요'), (b)오늘 겪은 구체 장면형('열을 재보니 39도였어요'), "
        "(c)계절·날씨 훅(시즌·장소 글). 결론 선제시('결론부터 말하면')는 쓰지 마라. 여기에 핵심 키워드를 자연스럽게 3회 넣어라.\n"
        "- **출처 표기 금지**: '다이닝코드 기준', '네이버 기준', '공식 홈페이지 기준', '~에 따르면', '~로 확인돼요', "
        "'(출처: ~)' 같은 출처·기준 밝히기는 AI 티가 나므로 쓰지 마라. 웹 리서치 사실은 출처 언급 없이 "
        "내가 아는 사실처럼 바로 써라. 시점은 '2026년 10월 현재'처럼 자연스럽게만.\n"
        "- 서론은 짧게: 첫 소제목 전 도입부는 기존 분량의 70% 수준(대략 3~4개 문단·공백 제외 200~300자)으로 "
        "압축하라. 인사·배경 설명·계기 늘어놓기를 줄이고 상황 1문장 → 결론/핵심 1문장 → 다룰 내용으로 "
        "바로 본론에 들어가라. 줄인 분량만큼 본론을 늘리지 말고 전체 글자수 규칙은 그대로 둬라.\n"
        "- 정보 밀도로 승부하라(상위노출·체류시간의 핵심). 제품은 스펙·수치·성분·인증·비교, "
        "육아 정보는 개월수·기간 수치와 단계별 방법론(가능하면 방법 명칭), "
        "장소는 위치·운영시간·주차·요금·가는법 5요소를 반드시 구체적으로 담아라.\n"
        "- 비교·스펙·요금/시간·준비물처럼 표로 보면 명확한 정보는 적극적으로 표로 만들어라(표는 강력한 "
        "상위노출 신호다). 특히 제품 스펙/비교, 장소 운영시간·요금은 표로 정리하라.\n"
        "- 소제목은 3~6개. 번호형(1. 2.) 또는 질문형('언제부터 써야 할까?')으로 쓰고, "
        "각 소제목이 하나의 정보 덩어리(스펙/단계/로컬정보 하나)를 담게 하라. "
        "7개 이상으로 잘게 쪼개지 마라 — AI 인용 상위 글은 3~6개 구간에 몰려 있다.\n"
        "- 본문 글자수는 아래 [목표 글 길이]를 하한으로 지키되, 공백 제외 2,200자를 크게 넘기지 마라. "
        "NAEO 실측 처방 밴드는 1,300~1,700자이고, 그 위로 부풀린 글은 인용에서 오히려 밀린다. "
        "의미 없는 늘리기·같은 말 반복은 금지.\n"
        "- 연관 검색어(관련 키워드)를 본문 전체에 20개 이상 자연스럽게 녹여라(맥락 없는 나열·키워드 스터핑 금지).\n"
        "- 같은 키워드를 20회 이상 반복하지 마라(과최적화는 오히려 감점). 동의어·연관어로 변주하라.\n\n"
        + link_rule
        + "\n\n"
        + video_rule
        + "\n\n[출력 형식]\n"
        "- suggested_keywords: 이 글의 추천 핵심 키워드 3~5개. 단일 대형 키워드보다 "
        "'세부 수식어 + 핵심어' 롱테일 조합을 우선 제안하라(브랜드·모델명, 용량/형태, 개월수, 연도, "
        "'후기·비교·총정리' 같은 정보형 어미). 경쟁 낮고 검색의도 뚜렷한 조합이 상위노출에 유리하다.\n"
        "- title_candidates: **[제목 규칙] T7(AI 티 빼기)이 최우선** — 독자가 검색창에 칠 말 + 본문에 실제로 있는 구체 사실 하나, "
        "'솔직 후기·이야기·담았어요·찾아본' 같은 상투어와 소유격 연쇄 금지. 그 위에서 T5의 서로 다른 구조(쉼표·파이프·괄호·질문·평문·말머리 중 3종)로 제목 3개. "
        "핵심 검색어는 앞 15자 안, 공백 제외 26~36자(롱테일 나열형만 45자까지). 숫자는 본문에 실제로 있는 월령·개수·규격일 때만 "
        "후보 0~2개에 넣고, 가격·금액은 제목에 쓰지 마라. 3개 모두 쉼표형이면 실패. 낚시성·과장 금지.\n"
        "- hashtags: 글 주제와 관련되고 네이버 SEO 를 고려한 해시태그. 기호(#) 없이 단어만, 핵심 키워드 "
        "+ 연관 검색어 조합으로. 기본은 10개, 단 협찬 가이드라인에 '필수 해시태그' 목록이 있으면 그 목록을 "
        "그대로(개수 제한 없이) 우선해 넣어라. 서로 중복되거나 너무 일반적이지 않게.\n"
        "- thumbnail_title: 썸네일에 넣을 짧은 제목을 1~2줄(배열)로. 각 줄은 10자 안팎으로 "
        "짧고 굵게. 예: ['서울형 키즈카페 신당점'] 또는 ['애착인형 언제부터?','돌 아기 시기와 종류'].\n"
        "- thumbnail_title_options: 위 thumbnail_title 과 같은 형식(각 후보 = 1~2줄 배열)의 "
        "**서로 다른 각도의 썸네일 문구 후보 3개**. 첫 번째 후보는 thumbnail_title 과 동일해도 된다. "
        "지역·핵심키워드를 앞에 두되 후보마다 톤/강조를 다르게(정보형·후기형·궁금증 유발형 등). "
        "예: [['제주 아르떼 키즈파크','16개월 비추'],['제주 실내 키즈파크','아르떼 후기'],['16개월 아기랑','아르떼 키즈파크']].\n"
        "- subheadings: 본문에 사용한 소제목들을 배열로 나열. ●·불릿·기호 없이 글자만"
        "(본문의 소제목과 글자까지 똑같이). 단 '루틴·순서·단계' 섹션의 소제목은 "
        "본문에 쓴 그대로(예: '1. 돌돌이로 침대 청소') 번호를 포함해 넣어라.\n"
        "- meta_description: 검색 노출·클릭 유도용 요약, **150자 이내**. 메인 키워드를 앞쪽에 포함하고 "
        "클릭하고 싶게 혜택/궁금증을 담아라. 이 문장이 제목 아래 회색 요약(본문 첫 줄)로 들어간다.\n"
        "- body: 소제목(간결한 문장형) + 본문. 사진 자리는 [사진N], 영상 자리는 [영상N] "
        "형식으로 표기. 사용할 사진/영상은 모두 한 번씩 본문에 배치.\n"
        "- 표: [표 규칙]의 A형(같은 기준 수치로 대상을 견주는 정확한 비교표) 또는 B형(날짜·단계 순서표)일 때만 "
        "넣고, 아니면 0개로 둬라(표는 글당 0~2개, 개수 채우기 금지). 형식은 [표]와 [/표] 사이에 한 줄이 한 행, "
        "칸은 '|'로 구분하고 **정확히 3칸(3열)**(첫 행은 머리글, 데이터 2행 이상, 칸 15자 이내, 표 안에 [사진N] 금지). "
        "머리글에는 비교 기준이나 순서 단위가 드러나야 한다('구분/내용/비고' 금지). 예:\n"
        "[표]\n제품 | 가격 | 무게\nA 유모차 | 389,000원 | 6.2kg\nB 유모차 | 459,000원 | 7.8kg\n[/표]\n"
        "[표]\n날짜 | 한 일 | 입면 시간\n10/3 | 의자 기법 시작 | 70분\n10/10 | 대응 원칙 통일 | 20분\n[/표]\n"
        "- 인용구: 본론 섹션 안에서 그 섹션의 핵심 판단·수치 한 문장을 [인용]과 [/인용] 사이로 넣어라"
        "(글 전체 2~4개). 서론 직후 결론 선요약 인용구는 쓰지 마라 — 서두와 본론이 같은 말을 반복하게 된다. "
        "글 맨 위(큰 제목·회색 요약 블록)에도 넣지 마라(제목 글자로 찍힌다). 본문에 이미 있는 문장을 "
        "인용구로 바꿔 넣는 것이지 같은 문장을 한 번 더 쓰는 게 아니다. 마크다운 '>' 는 쓰지 마라"
        "(네이버에서 꺾쇠 글자로 찍힌다). 예:\n"
        "[인용]발 130인 뽀식이는 140을 신겨야 두꺼운 양말을 신어도 앞코가 남았어요.[/인용]\n"
        "- photo_placement: 각 사진의 섹션만 정하고 caption 은 항상 빈 문자열(\"\")로 둬라"
        "(2026-09-27: 사진 밑에 설명 문구를 달지 않는다 — 유저가 직접 검토하며 필요하면 넣는다).\n"
        "- video_placement: 각 영상의 섹션과 짧은 설명(note).\n"
        "- confirm_needed: 사진/메모로 확정할 수 없어 사용자 검수가 필요한 항목"
        "(가격, 위치, 주차, 협찬 문구, 링크 등). 없으면 빈 배열."
    )
    system = [
        {"type": "text", "text": _stable_prefix, "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": system_str[len(_stable_prefix):]},
    ]

    section_list = "\n".join(f"{i+1}. {s}" for i, s in enumerate(structure["sections"]))
    photo_summary = analysis_summary_for_writer(image_analysis)

    len_hint = "(권장 1000~1300자)" if length <= 1000 else "(권장 1500~2000자)"
    user_text = f"""\
[글 유형] {structure['label']}
[권장 구조 — 이 순서를 따르되 자연스럽게]
{section_list}

[핵심 키워드] {keyword or '(미입력 — 직접 제안)'}
[목표 글 길이] 본문(body)은 **공백 제외 한글 {length}자 이상**{len_hint}. 재료(사용자 메모·가이드·웹 리서치)가 모자라면 그만큼만 쓰고 끝내라 — 설명서식 문단(용기 구조, 사용량 요령, 포장 뒷면, 일반 관리법)이나 사진에 보이는 것을 묘사하는 문단(인테리어·소품·간판 글자·그릇)으로 채우는 것보다 짧은 게 낫다. 늘려야 한다면 (1) 메모에 있는 경험을 더 구체적으로 (2) 실제 느낌 (3) 웹 리서치로 확인한 수치만 더한다. 단, 같은 말 반복이나 의미 없는 늘리기는 금지하고, 없는 사실을 지어내지도 마라. 체크리스트나 정보 나열도 불릿 없이 짧은 문장을 줄바꿈해서 쓴다.
[사진 노출 방식] {photo_style}
[첨부 영상 수] {video_count}

[사용자 메모 — 최우선 반영]
{memo.strip() or '(메모 없음)'}

[추가 입력]
{_format_optional(optional_fields)}

[사용할 사진과 분석 결과 — 사진을 어느 섹션에 둘지 정하는 용도다. 여기 적힌 피사체 설명을 본문 문장으로 옮기지 마라(독자는 사진을 직접 본다)]
{photo_summary}

위 정보를 바탕으로, 비비가 직접 쓴 것 같은 네이버 블로그 초안을 작성하라.
사진/영상은 본문 흐름에 맞게 [사진N]/[영상N]으로 배치하라.
확인되지 않은 정보는 지어내지 말고 confirm_needed 로 빼라.""" + ("\n\n" + checklist_rule if checklist_rule else "")

    post = call_json(
        model=config.WRITER_MODEL,
        system=system,
        content=[{"type": "text", "text": user_text}],
        schema=_POST_SCHEMA,
        max_tokens=32000,
    )

    # 이후의 부분 수정 단계(분량 늘리기, NAEO 보정)는 이미 쓴 본문을 톤 유지하며
    # 부분적으로 손보는 작업이라, 처음 쓸 때 필요했던 SEO 구조·리서치·벤치마킹·가이드라인
    # 원문까지 다시 보낼 필요가 없다(어차피 densify 는 그 사실들을 sources 로 따로 받는다).
    # 2026-09-20: 이 전체 system(2만자+)을 그대로 재사용해 매번 다시 보내던 걸 확인해
    # 문체·안전 규칙만 남긴 경량 버전으로 분리했다 — Opus로 한 번 더 쓰는 게 아니라
    # Sonnet 보정이라 비용 영향이 크다.
    # 2026-09-26: _expand_body 와 naeo_audit.densify 가 이 문자열을 완전히 그대로(같은
    # Sonnet 모델로) 두 번 보낸다 — cache_control 로 감싸 두 번째 호출부터 캐시로
    # 처리되게 한다(프롬프트 캐싱은 모델별로 별도 적용되므로 같은 모델일 때만 재사용된다).
    edit_system = cached_system_block(
        STYLE_RULES + "\n\n" + SAFETY_RULES + "\n\n" + TABLE_RULES + "\n\n" + profile_to_prompt(style_guide)
    )

    # 목표 길이(공백 제외) 미달이면 1회만 본문을 늘려 채운다(폰 즉시성 우선).
    # 과거 최대 3회 → Opus 대용량 호출이 최대 3연타로 붙어 수 분 지연되던 것을 축소.
    actual = _content_len(post.get("body", ""))
    if actual < length:
        expanded = _expand_body(edit_system, post.get("body", ""), length, actual)
        if _content_len(expanded) > actual:
            post["body"] = expanded

    # NAEO 인용 조건 검수 — 프롬프트로 시킨 걸 실제로 세어보고, 미달이면 1회 보정한다.
    # (숫자 문장 비율·표·소제목 수·제목 숫자. 자세한 근거는 prompts/naeo_rules.py 참고)
    if config.ENABLE_NAEO_AUDIT:
        result = naeo_audit.audit(post, length=length)
        # 보정에서 빼는 것 두 가지.
        #  · 분량 미달 — 위에서 이미 한 번 늘려봤다(같은 일 반복 방지).
        #  · 소제목 개수 — densify 프롬프트는 '소제목 문구를 그대로 유지하라'인데 이 지적은
        #    '합쳐라'라서 서로 모순이다. 모델이 합치면 본문만 바뀌고 subheadings 메타는
        #    그대로 남아, 워커가 소제목을 못 찾아 스타일을 못 입힌다(실측: 2/8개 적용).
        fixable = [i for i in result["issues"]
                   if not i.startswith(("분량 ", "소제목 ", "제목 "))]
        if fixable:
            print(f"  (보정 전) {naeo_audit.format_issues(result)}")
            sources = "\n\n".join(
                s for s in (
                    f"[사용자 메모]\n{memo.strip()}" if memo.strip() else "",
                    f"[추가 입력]\n{_format_optional(optional_fields)}",
                    f"[웹 리서치로 확인한 사실]\n{research_notes}" if research_notes else "",
                    f"[협찬 가이드/제품 설명서]\n{guideline[:2000]}" if guideline else "",
                    f"[사진 분석 — 배치 참고용. 여기서 물건 개수·색을 가져와 문장을 만들지 마라]\n{photo_summary}",
                ) if s
            )
            fixed = naeo_audit.densify(
                system=edit_system,
                body=post.get("body", ""),
                issues=fixable,
                sources=sources,
                need_table=bool(result.get("bad_tables")),
                need_numbers=result["numeric_ratio"] < result["numeric_target"],
                need_quote=not result["has_quote"],
                need_dedupe=bool(result.get("repetition")),
                need_disclaimer=bool(result.get("disclaimers")),
                need_filler=bool(result.get("fillers")),
                need_inventory=bool(result.get("photo_inventory")),
            )
            # 보정본이 분량을 깎아먹었으면(요약해버린 경우) 원문을 지킨다.
            # 중언부언 삭제는 분량을 깎는 게 목적이므로 하한을 75%로 낮춘다(요약해버리는 것만 막는다).
            _keep = 0.75 if (result.get("repetition") or result.get("disclaimers") or result.get("fillers") or result.get("photo_inventory")) else 0.9
            if fixed != post.get("body", "") and _content_len(fixed) >= result["content_len"] * _keep:
                post["body"] = fixed
            result = naeo_audit.audit(post, length=length)
        print(f"  {naeo_audit.format_issues(result)}")
        post["naeo_audit"] = result

    # 협찬 가이드 준수 검수 — 코드로 세어 어기면 1회 고치고, 그래도 남으면 사용자에게 올린다.
    if checklist:
        viol = guideline_checklist.verify(post, checklist)
        if viol:
            print("  ⚠️ 가이드 위반 " + str(len(viol)) + "건 → 수정: " + " / ".join(viol)[:300])
            post = guideline_checklist.repair(post, checklist, viol, edit_system)
            viol = guideline_checklist.verify(post, checklist)
        if viol:
            post["confirm_needed"] = list(post.get("confirm_needed") or []) + [
                {"item": "⚠️ 협찬 가이드 미충족", "note": x} for x in viol]
            print("  ⚠️ 가이드 미충족 남음: " + " / ".join(viol)[:300])
        else:
            print("  ✅ 가이드 체크리스트 통과")

    # 메모는 가이드를 보라고 하는데 실제 첨부·입력이 없으면 조용히 넘기지 않고 알린다.
    if not guideline and re.search(r"가이드|체험단\s*(안내|요청)|첨부", memo or ""):
        post["confirm_needed"] = list(post.get("confirm_needed") or []) + [
            {"item": "⚠️ 가이드 없음", "note": "메모에 가이드를 언급했는데 첨부·입력된 가이드가 없어요 — 가이드를 올려 다시 생성하세요."}]

    post["body"] = _strip_comment_bait(post.get("body", "") or "")

    # 안전망: 본문에 실제로 없는 소제목은 메타에서 뺀다. 남겨두면 워커가 없는 문단을
    # 찾아다니다 '일부 미적용'으로 끝난다(스타일이 안 입은 소제목이 본문 글씨로 남는다).
    _body = post.get("body", "") or ""
    _subs = [s for s in (post.get("subheadings") or []) if str(s).strip()]
    _alive = [s for s in _subs if str(s).strip() in _body]
    if len(_alive) != len(_subs):
        print(f"  소제목 메타 정리: {len(_subs)}개 → {len(_alive)}개 (본문에 없는 것 제거)")
        post["subheadings"] = _alive

    return post
