// config.py 의 입력 옵션을 그대로 미러링 (POST_TYPES / POST_LENGTHS / PHOTO_STYLES)
// 협찬 여부 축은 폐지 — 글 유형 하나로만 구분한다(협찬 고지가 필요하면 메모에 직접 적는다).

export const POST_TYPES: { label: string; key: string }[] = [
  { label: "맛집/카페 방문 후기", key: "restaurant" },
  { label: "정보성 포스팅", key: "info" },
  { label: "홈피드형(트렌드·이슈)", key: "hompiid" },
  { label: "여행 후기", key: "travel" },
  { label: "제품 리뷰", key: "product" },
  { label: "할인코드·프로모션 소개", key: "promo" },
];

export const POST_LENGTHS = [1500, 2000, 2500];

export const PHOTO_STYLES = ["정보 중심", "감성 중심", "시간순", "제품 디테일 중심"];

// 선택 입력 필드 (post_generator._format_optional 의 labels 와 동일)
export const OPTIONAL_FIELDS: { key: string; label: string }[] = [
  { key: "title_hint", label: "제목 후보" },
  { key: "must_include", label: "꼭 넣고 싶은 문장" },
  { key: "place_name", label: "방문 장소명" },
  { key: "product_name", label: "제품명" },
  { key: "brand", label: "브랜드명" },
  { key: "price", label: "가격" },
  { key: "location", label: "위치" },
  { key: "parking", label: "주차 정보" },
  { key: "reservation", label: "예약 정보" },
  { key: "pros", label: "좋았던 점" },
  { key: "cons", label: "아쉬웠던 점" },
  { key: "audience", label: "추천 대상" },
];

// draft.status 흐름
//  generating   폰이 글감 제출 → 맥 생성기 대기
//  draft_ready  맥 생성 완료 → 폰에서 편집
//  queued       사용자가 저장 → 맥 워커가 네이버 임시저장
//  posting/posted/error  기존 워커 상태
export const STATUS_LABEL: Record<string, string> = {
  generating: "초안 생성 중",
  draft_ready: "초안 완성",
  queued: "저장 대기",
  posting: "네이버 저장 중",
  posted: "임시저장 완료",
  error: "실패",
  ready: "대기",
  draft: "작성 중",
  uploading: "업로드 중",
  photo_stash: "임시저장(작성 전)", // 사진·키워드만 올려둔 상태 — 나중에 메모를 채워 글 작성
};
