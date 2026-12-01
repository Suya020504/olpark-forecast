# 서비스 화면용 데이터(site/data.json)를 공개 원자료에서 만든다. 실행: python 06_서비스/build_data.py (작업 폴더에서)
# 입력: 2024-07 입출차, 기관 공연 일정(2024-07, 2025-02~2026-08, 2026-12~2027-01), 주차장 혼잡도, 실시간 수집 기록
import csv, glob, io, json, os, re, statistics, sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, date

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
R = "02_데이터/원자료/"
P = lambda s: datetime.strptime(s[:16], "%Y-%m-%d %H:%M")

recs = [(P(r["입차일시"]), P(r["출차일시"])) for r in csv.DictReader(open(R + "15138735_올림픽공원 입출차 정보.csv", encoding="cp949"))]
occ = Counter()
for a, b in recs:
    t = a.replace(minute=0) + timedelta(hours=1)
    end = min(b, datetime(2024, 8, 1))
    while t <= end:
        occ[t] += 1
        t += timedelta(hours=1)
out10 = Counter(b.replace(minute=b.minute // 10 * 10) for a, b in recs)

DOME = {"2024-07-12": ("THE BOYZ", "19:00", 150), "2024-07-13": ("THE BOYZ", "17:00", 150), "2024-07-14": ("THE BOYZ", "16:00", 150),
        "2024-07-20": ("SG워너비", "18:00", 150), "2024-07-21": ("SG워너비", "17:00", 150), "2024-07-27": ("백현", "18:00", 120), "2024-07-28": ("백현", "16:00", 120)}
days = sorted({k.date() for k in occ if k.month == 7})
plain_wd = [d for d in days if d.weekday() < 4 and str(d) not in DOME]
base = {}
for name, sel in [("평일", plain_wd), ("주말", [date(2024, 7, 6), date(2024, 7, 7)])]:
    base[name] = [round(statistics.mean(occ[datetime.combine(d, datetime.min.time()) + timedelta(hours=h)] for d in sel)) for h in range(24)]
dmax = {str(d): max(occ[datetime.combine(d, datetime.min.time()) + timedelta(hours=h)] for h in range(24)) for d in days}
base_peak = statistics.median([dmax[str(d)] for d in plain_wd])

# 공연 시작 시각 기준 초과 곡선(시작 -4h ~ +6h): SG워너비 이틀과 THE BOYZ·백현을 따로 본다
def excess_curve(ds):
    nm, st, dur = DOME[ds]
    s = datetime.fromisoformat(ds + " " + st)
    d = date.fromisoformat(ds)
    b = base["평일"] if d.weekday() < 4 else base["주말"] if d.weekday() >= 5 else base["평일"]
    return [occ[s.replace(minute=0) + timedelta(hours=h)] - b[(s.hour + h) % 24] for h in range(-4, 7)]
shape_hi = [statistics.mean(v) for v in zip(*[excess_curve(d) for d in ("2024-07-20", "2024-07-21")])]
pk = max(shape_hi)
shape = [round(max(v, 0) / pk, 3) for v in shape_hi]  # 최고점 1로 맞춘 모양

hist = defaultdict(list)  # 가수별 실측 초과(2024-07)
for ds, (nm, st, dur) in DOME.items():
    hist[nm].append({"날짜": ds, "초과": dmax[ds] - base_peak, "근거": "2024-07 입출차 실측"})

# 2025 주차장 혼잡도: 만차 기록일(구역 하나라도 만차)
cong = list(csv.DictReader(open(R + "15164156_주차장 혼잡도 정보.csv", encoding="cp949")))
rec_day = defaultdict(list)
for r in cong:
    rec_day[r["등록일"]].append(r["혼잡도"])
ev = []
for f in sorted(glob.glob("02_데이터/외부/KSPOCO/2*.json")) + ["06_서비스/data/기관일정_202612_202701_원응답.json"]:
    d = json.load(open(f, encoding="utf-8"))
    parts = d if isinstance(d, list) else [p for v in d.values() for p in v]
    for part in parts:
        for e in (part if isinstance(part, list) else []):
            ev.append(e)
seen, shows = set(), []
for e in ev:
    if e["evtSeq"] in seen:
        continue
    seen.add(e["evtSeq"])
    shows.append({"seq": e["evtSeq"], "제목": e["title"].strip(), "장소": e["plc"].strip(), "시작일": e["beginDt"], "종료일": e["endDt"], "시간": e["tm"].strip(), "공연시간": e["ndTm"].strip(), "예매": e.get("evtLink", "")})

def artist_key(t):
    t = re.sub(r"[\[\]〈〉<>'‘’\"“”()（）［］:：\-–]", " ", t)
    for k in ["THE BOYZ", "SG워너비", "백현", "BAEKHYUN", "이승철", "DAVICHI", "다비치", "DAY6", "성시경", "TAEYEON", "에픽하이", "자우림", "비 RAIN", "박진영", "CRUSH", "XIA", "최유리", "박지현", "HYUKOH", "손태진", "영탁", "황영웅", "j-hope", "윤하"]:
        if k.lower() in t.lower():
            return {"BAEKHYUN": "백현", "다비치": "DAVICHI", "비 RAIN": "RAIN"}.get(k, k)
    return None

for s in shows:
    if "KSPO" not in s["장소"] or not ("2025-02-12" <= s["시작일"] <= "2025-11-30"):
        continue
    k = artist_key(s["제목"])
    b0, b1 = date.fromisoformat(s["시작일"]), date.fromisoformat(s["종료일"])
    if not k or (b1 - b0).days > 4:
        continue
    for i in range((b1 - b0).days + 1):
        d = str(b0 + timedelta(i))
        if d in rec_day:
            hist[k].append({"날짜": d, "만차기록": "만차" in rec_day[d], "근거": "2025 주차장 혼잡도 기록"})

upcoming = [s for s in shows if s["종료일"] >= "2026-12-01" and any(x in s["장소"] for x in ["KSPO", "올림픽홀", "핸드볼", "티켓링크"])]
for s in upcoming:
    s["가수키"] = artist_key(s["제목"])
    s["이력"] = hist.get(s["가수키"], []) if s["가수키"] else []

exit_curves = {}
for ds, (nm, st, dur) in DOME.items():
    en = datetime.fromisoformat(ds + " " + st) + timedelta(minutes=dur)
    exit_curves[ds] = [out10.get(en + timedelta(minutes=m), 0) for m in range(-30, 151, 10)]

rt = list(csv.DictReader(open("02_데이터/실측수집/실시간주차_5분간격.csv", encoding="utf-8-sig")))
data = {
    "생성시각": datetime.now().strftime("%Y-%m-%d %H:%M"),
    "평일_공연없는날_최대_중앙값": base_peak,
    "기준곡선": base,
    "초과모양_시작기준": {"시": list(range(-4, 7)), "비율": shape, "최고초과": round(pk)},
    "가수이력": hist,
    "다가오는공연": upcoming,
    "종료기준출차": {"분": list(range(-30, 151, 10)), **exit_curves},
    "실시간수집": [{"t": r["조회시각"], "v": int(r["parking_sum"])} for r in rt if r["parking_sum"]],
    "바탕값_추정": 1104,
}
os.makedirs("06_서비스/site", exist_ok=True)
json.dump(data, open("06_서비스/site/data.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
print("upcoming", len(upcoming), "| artists with history:", {k: len(v) for k, v in hist.items()})
for s in upcoming:
    print(s["시작일"], s["장소"][:12], s["가수키"], len(s["이력"]), s["제목"][:30])
print("shape", shape, "peak", pk)
