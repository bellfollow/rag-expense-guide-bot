"""데모용 가상 증빙 생성(테스트 전용, 실제 거래 아님). py -3.12 samples/make_receipts.py
상호·사업자번호·카드번호·승인번호는 전부 가상 값이다.

samples/receipts/  : 영수증·세금계산서 원본 이미지
samples/byulji9/   : 별지9호(예산집행 증빙서류) — 위에 신청 내용, 아래에 증빙 부착. 일부러 불일치를 심었다(CLAIMS의 기대).
"""
import os
import random
from PIL import Image, ImageDraw, ImageFilter, ImageFont

FONTS = "C:/Windows/Fonts/"


def font(size, name="gulim.ttc", index=1):  # 기본 굴림체(고정폭, POS 영수증 느낌)
    return ImageFont.truetype(FONTS + name, size, index=index)


def gothic(size, bold=False):
    return ImageFont.truetype(FONTS + ("NanumGothicBold.ttf" if bold else "NanumGothic.ttf"), size)


def myeongjo(size):
    return ImageFont.truetype(FONTS + "NanumMyeongjoBold.ttf", size)


# (파일명, 상호, 사업자번호|None, 대표자, 주소, 전화, 일시, 결제, 품목[(명, 단가, 수량)])
RECEIPTS = [
    ("01_재료비_전자부품.png", "(주)가나전자부품", "000-00-00001", "김가나", "서울 구로구 디지털로 000 (가상)", "02-000-0001",
     "2026-11-12 14:21:07", "카드", [("MCU 개발보드", 45000, 2), ("센서모듈", 8500, 10), ("점퍼케이블 세트", 6000, 3)]),
    ("02_식비.png", "한빛식당", "000-00-00002", "이한빛", "대전 유성구 대학로 000 (가상)", "042-000-0002",
     "2026-11-18 12:40:33", "법인카드", [("정식", 11000, 4), ("음료", 2000, 4)]),
    ("03_식비_주류포함.png", "다온호프", "000-00-00003", "박다온", "대전 서구 둔산로 000 (가상)", "042-000-0003",
     "2026-11-20 21:05:12", "법인카드", [("후라이드치킨", 22000, 2), ("생맥주 500cc", 5000, 6), ("소주", 5000, 3)]),
    ("04_여비_KTX.png", "가상철도(주)", "000-00-00004", "최철도", "서울 용산구 한강대로 000 (가상)", "1500-0000",
     "2026-11-25 07:30:45", "카드", [("KTX 서울-대전 일반실", 23700, 2)]),
    ("06_사업자번호_누락.png", "골목분식", None, "", "대전 유성구 궁동로 000 (가상)", "",
     "2026-11-19 13:10:02", "법인카드", [("김밥", 4000, 3), ("라면", 5000, 3)]),
    ("07_재료비_소모부품.png", "(주)바다전자", "000-00-00007", "한바다", "서울 금천구 가산로 000 (가상)", "02-000-0007",
     "2026-11-21 10:42:55", "카드", [("저항 키트", 12000, 2), ("브레드보드", 7000, 3)]),
    ("08_식비_심야.png", "새벽국밥", "000-00-00008", "윤새벽", "대전 중구 중앙로 000 (가상)", "042-000-0008",
     "2026-11-26 23:42:18", "법인카드", [("순대국밥", 10000, 3)]),
]

# 05: 외주용역은 전자세금계산서로 증빙(가이드라인 p.16 "전자세금계산서 발급 또는 연구비카드로 처리")
TAX_INVOICE = ("05_외주용역_세금계산서.png", "2026-11-28",
               ("000-00-00005", "(주)라온정밀", "정라온", "경기 시흥시 공단대로 000 (가상)", "제조업", "정밀가공"),
               ("000-00-99999", "가상대학교 산학협력단", "홍길동", "대전 유성구 대학로 000 (가상)", "교육서비스", "연구개발"),
               [("11", "28", "CNC 가공 외주(시제품 케이스)", "AL6061", 1, 1200000)])

# 별지9호 신청 내용: 증빙 파일 → (사용일자, 거래처, 금액, 사용목적, 비목, 기대)
CLAIMS = [
    ("01_재료비_전자부품.png", "2026-11-12", "(주)가나전자부품", 193000, "시제품 제어부 부품 구매",
     "시제품제작비 / 재료비", "일치"),
    ("02_식비.png", "2026-11-18", "한빛식당", 52000, "대전 출장 중 중식(4인)",
     "기타 사업운영 경비 / 국내여비(식비)", "일치 (출장 증빙 별도 확인)"),
    ("03_식비_주류포함.png", "2026-11-20", "다온호프", 89000, "대전 출장 중 석식(4인)",
     "기타 사업운영 경비 / 국내여비(식비)", "주류 포함 → 불인정"),
    ("04_여비_KTX.png", "2026-11-24", "가상철도(주)", 47400, "대전 출장 왕복 운임(2인)",
     "기타 사업운영 경비 / 국내여비(운임)", "일자 불일치 (신청 11-24 / 증빙 11-25)"),
    ("05_외주용역_세금계산서.png", "2026-11-28", "(주)라온정밀", 1320000, "시제품 케이스 CNC 가공",
     "시제품제작비 / 외주용역비", "일치 (과업지시서·견적서·검수조서 별도)"),
    ("06_사업자번호_누락.png", "2026-11-19", "골목분식", 27000, "대전 출장 중 중식(3인)",
     "기타 사업운영 경비 / 국내여비(식비)", "사업자번호 없음 → 증빙 미비"),
    ("07_재료비_소모부품.png", "2026-11-21", "(주)바다전자", 48000, "시제품 회로 시험용 부품",
     "시제품제작비 / 재료비", "금액 불일치 (신청 48,000 / 증빙 45,000)"),
    ("08_식비_심야.png", "2026-11-26", "새벽국밥", 30000, "시제품 재료 구입",
     "시제품제작비 / 재료비", "비목·목적 불일치 (국밥집을 재료비로) + 23:42 심야"),
    ("02_식비.png", "2026-11-18", "한빛식당", 52000, "대전 출장 중 중식(4인)",
     "기타 사업운영 경비 / 국내여비(식비)", "02와 같은 증빙 중복 신청"),
]


def render_receipt(shop, biz, owner, addr, tel, dt, pay, items, seed):
    W, M = 576, 28  # 80mm 감열지 폭(203dpi), 좌우 여백
    rnd = random.Random(seed)
    f, fs, fb, ft = font(22), font(18), font(26), font(34)
    lines = []  # 높이를 먼저 알아야 해서 모은 뒤 그린다

    def row(left, right="", fnt=f, h=30, center=False):
        lines.append((left, right if not center else "CENTER", fnt, h))

    def dash():
        lines.append(("-", None, None, 22))

    row("[ 영 수 증 ]", fnt=ft, h=52, center=True)
    row(shop, fnt=fb, h=40, center=True)
    if biz:
        row(f"사업자번호 {biz}   대표 {owner}", fnt=fs, h=26)
    row(addr, fnt=fs, h=26)
    if tel:
        row(f"TEL {tel}", fnt=fs, h=26)
    row(f"거래일시 {dt}", fnt=fs, h=26)
    row(f"POS 01   영수증번호 {seed:04d}-{rnd.randint(1000, 9999)}", fnt=fs, h=26)
    dash()
    lines.append(("HDR", None, fs, 28))
    dash()
    total = 0
    for name, price, qty in items:
        amt = price * qty
        total += amt
        lines.append(("ITEM", (name, price, qty, amt), f, 62))  # 품명 줄 + 금액 줄
    dash()
    supply = round(total / 1.1)
    row("과세물품가액", f"{supply:,}")
    row("부  가  세", f"{total - supply:,}")
    row("합      계", f"{total:,}", fnt=fb, h=40)
    dash()
    row("결제구분", f"{pay} / 일시불", fnt=fs, h=26)
    row("카드번호", f"0000-00**-****-{rnd.randint(1000, 9999)}", fnt=fs, h=26)
    row("승인번호", f"{rnd.randint(10**7, 10**8 - 1)}", fnt=fs, h=26)
    row("승인금액", f"{total:,}", fnt=fs, h=26)
    dash()
    row("감사합니다. 또 방문해 주세요.", fnt=fs, h=26, center=True)
    row("※ 테스트용 가상 영수증 (실제 거래 아님)", fnt=fs, h=26, center=True)

    H = 40 + sum(h for *_, h in lines) + 30
    img = Image.new("L", (W, H), 250)
    d = ImageDraw.Draw(img)
    y = 30
    for left, right, fnt, h in lines:
        if left == "-":
            for x in range(M, W - M, 10):
                d.line((x, y + 8, x + 5, y + 8), fill=60, width=2)
        elif left == "HDR":
            d.text((M, y), "품명", font=fnt, fill=20)
            for x, t in ((330, "단가"), (400, "수량"), (W - M, "금액")):
                d.text((x, y), t, font=fnt, fill=20, anchor="ra")
        elif left == "ITEM":
            name, price, qty, amt = right
            d.text((M, y), name, font=fnt, fill=15)
            d.text((330, y + 32), f"{price:,}", font=fs, fill=15, anchor="ra")
            d.text((400, y + 32), str(qty), font=fs, fill=15, anchor="ra")
            d.text((W - M, y + 32), f"{amt:,}", font=fnt, fill=15, anchor="ra")
        elif right == "CENTER":
            d.text((W // 2, y), left, font=fnt, fill=10, anchor="mt")
        else:
            d.text((M, y), left, font=fnt, fill=15)
            if right:
                d.text((W - M, y), right, font=fnt, fill=15, anchor="ra")
        y += h

    # 감열지 질감: 잔노이즈 + 아주 약한 번짐
    px = img.load()
    for _ in range(W * H // 40):
        x, yy = rnd.randrange(W), rnd.randrange(H)
        px[x, yy] = max(0, px[x, yy] - rnd.randint(5, 25))
    img = img.filter(ImageFilter.GaussianBlur(0.4))

    # 아래쪽 톱니 절단면
    mask = Image.new("L", (W, H), 255)
    md = ImageDraw.Draw(mask)
    for x in range(0, W, 12):
        md.polygon([(x, H), (x + 6, H - 8), (x + 12, H)], fill=0)
    out = Image.new("RGB", (W, H), (205, 205, 200))
    out.paste(img.convert("RGB"), mask=mask)
    return out


def grid(d, x0, y0, cols, rows, color, cells, f):
    """cols/rows: 너비·높이 목록. cells: {(r, c[, span]): text}. 표준 서식 칸 그리기."""
    xs = [x0]
    for w in cols:
        xs.append(xs[-1] + w)
    ys = [y0]
    for h in rows:
        ys.append(ys[-1] + h)
    d.rectangle((xs[0], ys[0], xs[-1], ys[-1]), outline=color, width=3)
    for y in ys[1:-1]:
        d.line((xs[0], y, xs[-1], y), fill=color, width=1)
    for (r, c, *span), text in cells.items():
        x1 = xs[c + (span[0] if span else 1)]
        d.line((xs[c], ys[r], xs[c], ys[r + 1]), fill=color, width=1)
        d.text(((xs[c] + x1) // 2, (ys[r] + ys[r + 1]) // 2), str(text), font=f, fill=(20, 20, 20), anchor="mm")
    return ys[-1]


def render_tax_invoice(fn, date, sup, buy, items):
    W, H, C = 1400, 900, (40, 70, 170)  # 공급받는자 보관용(청색)
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    f, fs, fb = gothic(20), gothic(17), gothic(22, bold=True)
    d.rectangle((30, 30, W - 30, H - 30), outline=C, width=4)
    d.text((W // 2 - 120, 75), "전 자 세 금 계 산 서", font=gothic(40, bold=True), fill=C, anchor="mm")
    d.text((W - 60, 60), "(공급받는자 보관용)", font=fs, fill=C, anchor="ra")
    d.text((W - 60, 90), "승인번호 20261128-00000000-00000001 (가상)", font=fs, fill=C, anchor="ra")
    y0 = 120
    for i, (title, (reg, name, ceo, addr, kind, item)) in enumerate((("공급자", sup), ("공급받는자", buy))):
        x0 = 40 + i * 665
        d.rectangle((x0, y0, x0 + 40, y0 + 240), outline=C, width=2)
        for j, ch in enumerate(title):
            d.text((x0 + 20, y0 + 120 + (j - len(title) / 2 + 0.5) * 30), ch, font=fb, fill=C, anchor="mm")
        grid(d, x0 + 40, y0, [110, 210, 70, 215], [60, 60, 60, 60], C, {
            (0, 0): "등록번호", (0, 1, 3): reg,
            (1, 0): "상호", (1, 1): name, (1, 2): "성명", (1, 3): ceo,
            (2, 0): "사업장", (2, 1, 3): addr,
            (3, 0): "업태", (3, 1): kind, (3, 2): "종목", (3, 3): item,
        }, f)
    supply = sum(q * p for *_, q, p in items)
    tax = supply // 10
    y = grid(d, 40, y0 + 260, [330, 330, 330, 330], [50, 55], C, {
        (0, 0): "작성일자", (0, 1): "공급가액", (0, 2): "세액", (0, 3): "수정사유",
        (1, 0): date, (1, 1): f"{supply:,}", (1, 2): f"{tax:,}", (1, 3): "",
    }, f)
    rows = {(0, 0): "월", (0, 1): "일", (0, 2): "품목", (0, 3): "규격", (0, 4): "수량",
            (0, 5): "단가", (0, 6): "공급가액", (0, 7): "세액"}
    for r, (m, dd, name, spec, q, p) in enumerate(items, 1):
        rows.update({(r, 0): m, (r, 1): dd, (r, 2): name, (r, 3): spec, (r, 4): q,
                     (r, 5): f"{p:,}", (r, 6): f"{q * p:,}", (r, 7): f"{q * p // 10:,}"})
    for r in range(len(items) + 1, 4):
        rows.update({(r, c): "" for c in range(8)})
    y = grid(d, 40, y + 20, [60, 60, 400, 140, 90, 190, 210, 170], [45] * 4, C, rows, f)
    grid(d, 40, y + 20, [270, 220, 220, 220, 390], [45, 50], C, {
        (0, 0): "합계금액", (0, 1): "현금", (0, 2): "수표", (0, 3): "어음", (0, 4): "외상미수금",
        (1, 0): f"{supply + tax:,}", (1, 1): "", (1, 2): "", (1, 3): "", (1, 4): f"{supply + tax:,}",
    }, f)
    d.text((W - 60, H - 70), "이 금액을 (청구) 함", font=fb, fill=C, anchor="ra")
    d.text((60, H - 70), "※ 테스트용 가상 세금계산서 (실제 거래 아님)", font=fs, fill=(200, 0, 0))
    return img


def render_byulji9(date, vendor, amount, purpose, bimok, evidence):
    W, H = 1240, 1754  # A4, 150dpi
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    f, fl, C = gothic(24), gothic(24, bold=True), (0, 0, 0)
    d.text((80, 70), "별지 제9호", font=gothic(22), fill=C)
    d.text((W // 2, 150), "공공기술 기반 시장연계 창업탐색 지원사업 (실험실창업탐색팀)", font=gothic(24), fill=C, anchor="mm")
    d.text((W // 2, 220), "예 산 집 행 증 빙 서 류", font=myeongjo(46), fill=C, anchor="mm")
    y = grid(d, 80, 290, [150, 230, 130, 270, 110, 190], [70, 70], C, {
        (0, 0): "사용일자", (0, 1): date, (0, 2): "거래처", (0, 3): vendor, (0, 4): "금 액", (0, 5): f"{amount:,}원",
        (1, 0): "사용목적", (1, 1, 3): purpose, (1, 4): "비 목", (1, 5): "",
    }, fl)
    # 비목 칸은 글이 길어 칸 안에 두 줄로
    top, bot = bimok.split(" / ")
    d.text((1065, y - 50), top, font=gothic(17), fill=C, anchor="mm")
    d.text((1065, y - 22), bot, font=gothic(19, bold=True), fill=C, anchor="mm")
    box = (80, y + 30, W - 80, H - 260)
    d.rectangle(box, outline=C, width=3)
    d.text((110, y + 55), "☞ 증빙 자료(영수증, 사진 등)", font=f, fill=C)
    # 증빙을 스캔해 붙인 듯: 축소, 살짝 기울임
    bw, bh = box[2] - box[0] - 120, box[3] - box[1] - 160
    ev = evidence.copy()
    ev.thumbnail((bw, bh))
    ev = ev.rotate(random.Random(amount).uniform(-2, 2), expand=True, fillcolor="white")
    img.paste(ev, ((box[0] + box[2] - ev.width) // 2, box[1] + 90 + (bh - ev.height) // 2))
    d.text((W - 120, H - 210), "작 성 일:  2026 .  12 .  01 .", font=f, fill=C, anchor="ra")
    d.text((W - 120, H - 165), "팀    명:  가상탐색팀", font=f, fill=C, anchor="ra")
    d.text((W - 120, H - 120), "작 성 자:  홍길동   (인)", font=f, fill=C, anchor="ra")
    d.text((80, H - 70), "※ 테스트용 가상 서류 (실제 신청 아님)", font=gothic(18), fill=(200, 0, 0))
    return img


if __name__ == "__main__":
    os.makedirs("samples/receipts", exist_ok=True)  # 이미지는 gitignore — clone 후 재생성
    os.makedirs("samples/byulji9", exist_ok=True)
    ev = {}
    for i, (fn, *args) in enumerate(RECEIPTS, 1):
        ev[fn] = render_receipt(*args, seed=i)
    ev[TAX_INVOICE[0]] = render_tax_invoice(*TAX_INVOICE)
    for fn, img in ev.items():
        img.save(f"samples/receipts/{fn}")
    for n, (fn, *claim, expect) in enumerate(CLAIMS, 1):
        out = f"{n:02d}_별지9호.png"
        render_byulji9(*claim, ev[fn]).save(f"samples/byulji9/{out}")
        print(f"{out}\t← {fn}\t{expect}")
