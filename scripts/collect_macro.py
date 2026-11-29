#!/usr/bin/env python3
"""글로벌 유동성·수급 지표 20개를 모아 data/macro.json 에 저장한다 (GitHub Actions가 매시간 실행).

- 출처 (모두 키 없이 쓰는 공개 데이터)
  · FRED (미국 세인트루이스 연은) fredgraph.csv — 연준·금리·신용·통화량 대부분
  · Yahoo Finance 차트 API — DXY · VIX · MOVE · 엔달러 (장중 값. 실패하면 FRED 대체 시리즈)
  · DefiLlama — 스테이블코인 전체 시가총액
  · CFTC 공개 API — S&P500 E-mini 선물 포지션 (TFF 보고서, 매주 금요일 공개)
  · FINRA — 증거금 부채 (월간 엑셀)
- 지표마다 '확장(+) / 긴축(−)' 점수를 −2~+2 로 매긴다 → 강한확장 · 확장 · 신호없음 · 긴축 · 강한긴축
  · 변화형: 최근 변화량을 '최근 3년 동안 같은 기간 변화량이 보통 얼마나 흔들렸나(표준편차)'로 나눈 z 값
            |z| ≥ 0.6 이면 한 단계, ≥ 1.6 이면 두 단계
  · 수준형: 지표별 고정 기준선 (VIX 13/16/22/30 등)
  · 혼합형: 수준 점수와 변화 점수의 평균 (반올림)
- 표준 라이브러리만 사용 (설치할 것 없음). 한 출처가 실패해도 나머지는 그대로 저장한다.
"""
import csv, datetime as dt, io, json, math, os, re, statistics, sys, time, urllib.parse, urllib.request, zipfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

OUT = os.environ.get('MACRO_OUT', 'data/macro.json')
HIST = os.environ.get('MACRO_HIST', 'data/macro_history.json')
HIST_KEEP = 24 * 400            # 시간별 종합 점수 약 400일치
START = '2016-01-01'            # FRED 받을 시작일 (3년 표준편차 + 1년 차트에 충분)
UA = 'Mozilla/5.0 (compatible; vol-dashboard-macro-collector)'
UTC = dt.timezone.utc
TIER = {2: '강한확장', 1: '확장', 0: '신호없음', -1: '긴축', -2: '강한긴축'}
Z1, Z2 = 0.6, 1.6               # z 기준: 한 단계 · 두 단계

GROUPS = [
    ('cb',   '중앙은행 · 통화량'),
    ('rate', '금리 · 달러'),
    ('risk', '자금시장 · 신용 · 변동성'),
    ('flow', '수급 · 포지셔닝'),
]


# ---------------------------------------------------------------- 받아오기
def get(url, tries=3, timeout=40):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
    last = None
    for a in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(3 * (a + 1))
    raise last


def d(s):
    return dt.date.fromisoformat(s[:10])


FRED_KEY = os.environ.get('FRED_API_KEY', '').strip()


def fred(sid):
    """FRED 시리즈 → [(date, value)] 오름차순. API 키가 있으면 공식 API(안정적), 없으면 CSV."""
    out = []
    if FRED_KEY:
        url = ('https://api.stlouisfed.org/fred/series/observations?series_id=%s&api_key=%s'
               '&file_type=json&observation_start=%s' % (sid, FRED_KEY, START))
        j = json.loads(get(url, tries=4, timeout=45))
        for o in j.get('observations', []):
            if o.get('value') in (None, '', '.'):
                continue
            try:
                out.append((d(o['date']), float(o['value'])))
            except ValueError:
                pass
    else:
        raw = get(f'https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={START}',
                  tries=3, timeout=30).decode('utf-8')
        for r in list(csv.reader(io.StringIO(raw)))[1:]:
            if len(r) < 2 or r[1] in ('', '.'):
                continue
            try:
                out.append((d(r[0]), float(r[1])))
            except ValueError:
                pass
    if not out:
        raise ValueError(f'{sid} 빈 데이터')
    return out


def yahoo(sym):
    """Yahoo 일봉 종가 5년 + 지금 장중 가격을 마지막 값으로."""
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?range=5y&interval=1d'
    j = json.loads(get(url))
    r = j['chart']['result'][0]
    ts, cl = r.get('timestamp') or [], r['indicators']['quote'][0].get('close') or []
    m = {}
    for t, c in zip(ts, cl):
        if c is not None:
            m[dt.datetime.fromtimestamp(t, UTC).date()] = float(c)
    meta = r.get('meta', {})
    if meta.get('regularMarketPrice') and meta.get('regularMarketTime'):
        m[dt.datetime.fromtimestamp(meta['regularMarketTime'], UTC).date()] = float(meta['regularMarketPrice'])
    out = sorted(m.items())
    if len(out) < 100:
        raise ValueError(f'{sym} 데이터 부족')
    return out


def stables():
    """DefiLlama 스테이블코인 전체 유통량(USD, 일별)."""
    j = json.loads(get('https://stablecoins.llama.fi/stablecoincharts/all'))
    out = []
    for x in j:
        tot = sum(v for v in (x.get('totalCirculatingUSD') or {}).values() if isinstance(v, (int, float)))
        if tot > 0:
            out.append((dt.datetime.fromtimestamp(int(x['date']), UTC).date(), tot))
    if not out:
        raise ValueError('스테이블코인 빈 데이터')
    return out


def cot():
    """CFTC TFF: S&P500 E-mini (13874A) 자산운용사 + 레버리지펀드 순매수 ÷ 미결제약정 (%)."""
    q = urllib.parse.urlencode({'cftc_contract_market_code': '13874A',
                                '$order': 'report_date_as_yyyy_mm_dd DESC', '$limit': '400'})
    j = json.loads(get('https://publicreporting.cftc.gov/resource/gpe5-46if.json?' + q))
    out = {}
    for x in j:
        f = lambda k: float(x.get(k) or 0)
        oi = f('open_interest_all')
        if oi <= 0:
            continue
        net = f('asset_mgr_positions_long') - f('asset_mgr_positions_short') + f('lev_money_positions_long') - f('lev_money_positions_short')
        out[d(x['report_date_as_yyyy_mm_dd'])] = net / oi * 100
    if not out:
        raise ValueError('CFTC 빈 데이터')
    return sorted(out.items())


def _col(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def xlsx_rows(b):
    """엑셀(xlsx) 첫 시트를 [{열번호: 값}] 로 (표준 라이브러리만)."""
    z = zipfile.ZipFile(io.BytesIO(b))
    M = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    ss = []
    if 'xl/sharedStrings.xml' in z.namelist():
        for si in ET.fromstring(z.read('xl/sharedStrings.xml')).iter(M + 'si'):
            ss.append(''.join(t.text or '' for t in si.iter(M + 't')))
    sheets = sorted((n for n in z.namelist() if re.match(r'xl/worksheets/sheet\d+\.xml$', n)),
                    key=lambda n: int(re.search(r'(\d+)\.xml$', n).group(1)))
    rows = []
    for r in ET.fromstring(z.read(sheets[0])).iter(M + 'row'):
        row = {}
        for c in r.iter(M + 'c'):
            col = _col(re.match(r'[A-Z]+', c.get('r', 'A')).group())
            t, v = c.get('t'), c.find(M + 'v')
            if t == 'inlineStr':
                row[col] = ''.join(x.text or '' for x in c.iter(M + 't'))
            elif v is not None and v.text is not None:
                row[col] = ss[int(v.text)] if t == 's' else v.text
        rows.append(row)
    return rows


MON = {m: i + 1 for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'])}


def month_of(v):
    v = str(v).strip()
    try:
        x = float(v)
        if 20000 < x < 80000:                   # 엑셀 날짜 일련번호
            dd = dt.date(1899, 12, 30) + dt.timedelta(days=int(x))
            return dt.date(dd.year, dd.month, 1)
    except ValueError:
        pass
    m = re.match(r'^(\d{4})[-/](\d{1,2})', v)
    if m:
        return dt.date(int(m.group(1)), int(m.group(2)), 1)
    m = re.match(r'^([A-Za-z]{3})[a-z]*[-\s](\d{2,4})$', v)
    if m and m.group(1).lower() in MON:
        y = int(m.group(2))
        return dt.date(y + 2000 if y < 100 else y, MON[m.group(1).lower()], 1)
    return None


def finra():
    """FINRA 증거금 부채 (고객 증거금 계좌 차변 잔액, 백만 달러, 월간)."""
    rows = xlsx_rows(get('https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx'))
    col = None
    out = {}
    for row in rows:
        if col is None:
            for k, v in row.items():
                if 'debit' in str(v).lower():
                    col = k
                    break
            continue
        m = month_of(row.get(0, ''))
        try:
            val = float(str(row.get(col, '')).replace(',', ''))
        except ValueError:
            continue
        if m:
            out[m] = val
    if len(out) < 24:
        raise ValueError('FINRA 표 형식이 바뀐 것 같음')
    return sorted(out.items())


# ---------------------------------------------------------------- 계산 도우미
def last_le(s, day):
    """s에서 day 이하 가장 최근 값."""
    lo, hi = 0, len(s) - 1
    if not s or s[0][0] > day:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if s[mid][0] <= day:
            lo = mid
        else:
            hi = mid - 1
    return s[lo][1]


def month_end(day):
    nx = dt.date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    return nx - dt.timedelta(days=1)


def monthly_mean(s):
    g = {}
    for day, v in s:
        g.setdefault(dt.date(day.year, day.month, 1), []).append(v)
    return sorted((k, sum(v) / len(v)) for k, v in g.items())


def chg(a, b, kind):
    return a - b if kind == 'diff' else (a / b - 1) * 100


def zchg(s, lag, kind='diff', years=3):
    """(최근 lag개 관측 동안의 변화, z) — z = 변화 ÷ 최근 years년 같은 기간 변화의 표준편차."""
    if len(s) <= lag + 10:
        return None, None
    cut = s[-1][0] - dt.timedelta(days=int(365.25 * years))
    xs = [chg(s[i][1], s[i - lag][1], kind) for i in range(lag, len(s)) if s[i][0] >= cut and s[i - lag][1]]
    if len(xs) < 10:
        return None, None
    sd = statistics.pstdev(xs)
    return xs[-1], (xs[-1] / sd if sd else 0.0)


def z_score(z, up):
    """z → −2~+2. up=+1 이면 오를수록 확장, −1 이면 오를수록 긴축."""
    if z is None:
        return 0
    x = z * up
    return 2 if x >= Z2 else 1 if x >= Z1 else -2 if x <= -Z2 else -1 if x <= -Z1 else 0


def lvl_score(v, cuts, up):
    """cuts 오름차순 4개. 구간 0~4 → −2~+2 (up=−1 이면 뒤집음)."""
    k = sum(v > c for c in cuts) - 2
    return k if up > 0 else -k


def rnd(x):
    return int(math.copysign(math.floor(abs(x) + 0.5), x))


def spark(s, days=400, n=120):
    """최근 days일을 최대 n개 점으로 (차트용)."""
    if not s:
        return []
    cut = s[-1][0] - dt.timedelta(days=days)
    xs = [p for p in s if p[0] >= cut]
    step = max(1, math.ceil(len(xs) / n))
    pick = xs[::-1][::step][::-1]
    if pick[-1] != xs[-1]:
        pick.append(xs[-1])
    return [[p[0].isoformat(), round(p[1], 6)] for p in pick]


def money(v_bn):
    """십억 달러 → $1.23T / $456B."""
    a = abs(v_bn)
    return ('−' if v_bn < 0 else '') + (f'${a / 1000:.2f}T' if a >= 1000 else f'${a:.0f}B' if a >= 10 else f'${a:.1f}B')


def sgn(x, fmt):
    return ('+' if x >= 0 else '−') + fmt(abs(x))


def zt(z):
    return '' if z is None else f' {z:+.1f}'


# ---------------------------------------------------------------- 지표 20개
# 각 함수는 R(원본 시리즈 dict)을 받아 dict를 돌려준다:
#   series(차트용) · value · vtxt(현재값) · ctxt(변화) · score · z · rule(판정 근거) · asof · src
def ind_netliq(R):
    w, t, r = R['WALCL'], R['WTREGEN'], R['RRPONTSYD']
    s = []
    for day, v in w:
        tv, rv = last_le(t, day), last_le(r, day)
        if tv is not None and rv is not None:
            s.append((day, v / 1000 - tv / 1000 - rv))     # WALCL·WTREGEN 백만 달러 → 십억, RRP는 원래 십억
    c, z = zchg(s, 4)
    v = s[-1][1]
    return dict(series=s, value=v, vtxt=money(v), ctxt=f'4주 {sgn(c, money)}', z=z, score=z_score(z, 1),
                rule=f'4주 변화 z{zt(z)} (오를수록 확장)',
                sub=f'대차대조표 {money(w[-1][1] / 1000)} − TGA {money(t[-1][1] / 1000)} − 역레포 {money(r[-1][1])}',
                src='FRED WALCL − WTREGEN − RRPONTSYD')


def ind_dxy(R):
    s, src = (R['DXY'], 'Yahoo DX-Y.NYB') if R.get('DXY') else (R['DTWEXBGS'], 'FRED DTWEXBGS (광의 달러지수 · DXY 대체)')
    c, z = zchg(s, 20, 'pct')
    return dict(series=s, value=s[-1][1], vtxt=f'{s[-1][1]:.2f}', ctxt=f'20일 {c:+.2f}%', z=z, score=z_score(z, -1),
                rule=f'20거래일 변화율 z{zt(z)} (오를수록 긴축)', src=src)


def _yield(R, sid, label):
    s = R[sid]
    c, z = zchg(s, 20)
    return dict(series=s, value=s[-1][1], vtxt=f'{s[-1][1]:.2f}%', ctxt=f'20일 {c * 100:+.0f}bp', z=z, score=z_score(z, -1),
                rule=f'20거래일 변화 z{zt(z)} (오를수록 긴축)', src=f'FRED {sid}')


def ind_us10(R):
    return _yield(R, 'DGS10', '10년물')


def ind_us2(R):
    return _yield(R, 'DGS2', '2년물')


def _mix(s, cuts, up, lag, kind, fmtv, fmtc, cut_txt):
    c, z = zchg(s, lag, kind)
    v = s[-1][1]
    a, b = lvl_score(v, cuts, up), z_score(z, up)
    return dict(series=s, value=v, vtxt=fmtv(v), ctxt=fmtc(c), z=z, score=rnd((a + b) / 2),
                rule=f'수준 {a:+d} ({cut_txt}) · 변화 {b:+d} (z{zt(z)}) → 평균')


def ind_hy(R):
    o = _mix(R['BAMLH0A0HYM2'], [3.0, 3.5, 4.5, 6.0], -1, 20, 'diff', lambda v: f'{v:.2f}%',
             lambda c: f'20일 {c * 100:+.0f}bp', '3.0/3.5/4.5/6.0% 기준')
    o['src'] = 'FRED BAMLH0A0HYM2'
    return o


def ind_vix(R):
    s, src = (R['VIX'], 'Yahoo ^VIX') if R.get('VIX') else (R['VIXCLS'], 'FRED VIXCLS')
    o = _mix(s, [13, 16, 22, 30], -1, 20, 'diff', lambda v: f'{v:.1f}', lambda c: f'20일 {c:+.1f}', '13/16/22/30 기준')
    o['src'] = src
    return o


def ind_jpy(R):
    s, src = (R['JPY'], 'Yahoo JPY=X') if R.get('JPY') else (R['DEXJPUS'], 'FRED DEXJPUS')
    c, z = zchg(s, 20, 'pct')
    return dict(series=s, value=s[-1][1], vtxt=f'{s[-1][1]:.2f}', ctxt=f'20일 {c:+.2f}%', z=z, score=z_score(z, 1),
                rule=f'20거래일 변화율 z{zt(z)} (엔 약세 = 캐리 확대 = 확장 · 엔 급강세 = 캐리 청산 = 긴축)', src=src)


def ind_stable(R):
    s = [(day, v / 1e9) for day, v in R['STABLE']]
    c, z = zchg(s, 30, 'pct')
    return dict(series=s, value=s[-1][1], vtxt=money(s[-1][1]), ctxt=f'30일 {c:+.2f}%', z=z, score=z_score(z, 1),
                rule=f'30일 증가율 z{zt(z)} (늘수록 확장)', src='DefiLlama 전체 스테이블코인')


def ind_m2(R):
    s = R['M2SL']
    c, z = zchg(s, 3, 'pct')
    yoy = (s[-1][1] / s[-13][1] - 1) * 100 if len(s) > 13 else None
    return dict(series=s, value=s[-1][1], vtxt=money(s[-1][1]), ctxt=f'3개월 {c:+.2f}%' + (f' · 1년 {yoy:+.1f}%' if yoy is not None else ''),
                z=z, score=z_score(z, 1), rule=f'3개월 증가율 z{zt(z)} (늘수록 확장)',
                sub='글로벌 M2 합계는 무료 데이터로 매월 안정적으로 받기 어려워 미국 M2로 대신함', src='FRED M2SL')


def ind_reserves(R):
    s = [(day, v / 1000) for day, v in R['WRESBAL']]          # 백만 → 십억 달러
    c, z = zchg(s, 4)
    return dict(series=s, value=s[-1][1], vtxt=money(s[-1][1]), ctxt=f'4주 {sgn(c, money)}', z=z, score=z_score(z, 1),
                rule=f'4주 변화 z{zt(z)} (늘수록 확장)', src='FRED WRESBAL')


def ind_cb(R):
    ecb, boj, eur, jpy = R['ECBASSETSW'], R['JPNASSETS'], R['DEXUSEU'], R['DEXJPUS']
    s = []
    for m, bv in boj:
        e = month_end(m)
        ev, fx1, fx2 = last_le(ecb, e), last_le(eur, e), last_le(jpy, e)
        if None in (ev, fx1, fx2):
            continue
        s.append((m, ev * 1e6 * fx1 / 1e9 + bv * 1e8 / fx2 / 1e9))   # 십억 달러
    c, z = zchg(s, 3, 'pct')
    return dict(series=s, value=s[-1][1], vtxt=money(s[-1][1]), ctxt=f'3개월 {c:+.2f}% (달러 환산)', z=z, score=z_score(z, 1),
                rule=f'3개월 증가율 z{zt(z)} (늘수록 확장)',
                sub='ECB + 일본은행 총자산을 달러로 환산한 합계 (중국 인민은행은 무료 월간 데이터가 없어 제외) · 환율 변동도 포함됨',
                src='FRED ECBASSETSW · JPNASSETS · DEXUSEU · DEXJPUS')


def ind_ratediff(R):
    us = dict(monthly_mean(R['DGS10']))
    de, jp = dict(R['IRLTLT01DEM156N']), dict(R['IRLTLT01JPM156N'])
    s = [(m, us[m] - (de[m] + jp[m]) / 2) for m in sorted(us) if m in de and m in jp]
    c, z = zchg(s, 3)
    return dict(series=s, value=s[-1][1], vtxt=f'{s[-1][1]:+.2f}%p', ctxt=f'3개월 {c * 100:+.0f}bp', z=z, score=z_score(z, -1),
                rule=f'3개월 변화 z{zt(z)} (벌어질수록 달러로 자금이 몰리는 쪽 = 긴축)',
                sub='미국 10년물 − (독일 10년물 + 일본 10년물) ÷ 2, 월평균', src='FRED DGS10 · IRLTLT01DEM156N · IRLTLT01JPM156N')


def ind_sofr(R):
    so, io_ = R['SOFR'], dict(R['IORB'])
    s = [(day, (v - io_[day]) * 100) for day, v in so if day in io_]   # bp
    v = sum(x[1] for x in s[-5:]) / len(s[-5:])
    rp = R.get('RPONTSYD') or []
    srf = sum(x[1] for x in rp[-5:]) / len(rp[-5:]) if rp else 0.0
    sc = lvl_score(v, [-8, -2, 2, 10], -1)
    note = ''
    if srf >= 50:
        sc, note = -2, ' · 연준 레포 사용 5일 평균 $50B 이상 → 강한긴축'
    elif srf >= 25:
        sc, note = min(sc, -1), ' · 연준 레포 사용 5일 평균 $25B 이상 → 최소 긴축'
    return dict(series=s, value=v, vtxt=f'{v:+.1f}bp', ctxt=f'SRF·레포 5일 평균 {money(srf)}', z=None, score=sc,
                rule=f'SOFR−IORB 5일 평균 수준 (−8/−2/+2/+10bp 기준, 높을수록 단기자금 부족){note}',
                sub='SRF·레포 = 연준 상설레포 등 일시 공개시장 레포 매입액 (월말·분기말엔 일시적으로 늘 수 있음)',
                src='FRED SOFR · IORB · RPONTSYD')


def ind_real(R):
    s = R['DFII10']
    c, z = zchg(s, 20)
    return dict(series=s, value=s[-1][1], vtxt=f'{s[-1][1]:.2f}%', ctxt=f'20일 {c * 100:+.0f}bp', z=z, score=z_score(z, -1),
                rule=f'20거래일 변화 z{zt(z)} (오를수록 긴축)', src='FRED DFII10')


def ind_curve(R):
    s = R['T10Y2Y']
    v = s[-1][1]
    c, _ = zchg(s, 20)
    return dict(series=s, value=v, vtxt=f'{v * 100:+.0f}bp', ctxt=f'20일 {c * 100:+.0f}bp', z=None,
                score=lvl_score(v, [-0.5, 0, 0.5, 1.5], 1),
                rule='수준 (−50/0/+50/+150bp 기준, 역전이 깊을수록 긴축 기조 · 가팔라질수록 완화 기조)',
                sub='장단기 차이는 정책 기조의 대용 지표 — 금리가 같이 오르며 가팔라지는 경우(베어 스티프닝)는 완화가 아닐 수 있음',
                src='FRED T10Y2Y')


def ind_move(R):
    o = _mix(R['MOVE'], [75, 90, 110, 130], -1, 20, 'diff', lambda v: f'{v:.1f}', lambda c: f'20일 {c:+.1f}', '75/90/110/130 기준')
    o['src'] = 'Yahoo ^MOVE'
    return o


def ind_nfci(R):
    o = _mix(R['NFCI'], [-0.55, -0.35, 0, 0.5], -1, 4, 'diff', lambda v: f'{v:+.2f}', lambda c: f'4주 {c:+.2f}',
             '−0.55/−0.35/0/+0.5 기준, 0보다 낮으면 평균보다 느슨')
    o['src'] = 'FRED NFCI (시카고 연은)'
    return o


def ind_mmf(R):
    s = R['WRMFNS']
    c, z = zchg(s, 4, 'pct')
    return dict(series=s, value=s[-1][1], vtxt=money(s[-1][1]), ctxt=f'4주 {c:+.2f}%', z=z, score=z_score(z, -1),
                rule=f'4주 증가율 z{zt(z)} (빠르게 늘면 현금으로 피신 = 긴축 · 줄면 위험자산으로 이동 = 확장)',
                sub='리테일 MMF만 (기관 MMF 주간 시리즈는 FRED에서 2021년 중단). 전체 MMF는 ICI 주간 통계 참고',
                src='FRED WRMFNS')


def ind_cot(R):
    s = R['COT']
    v = s[-1][1]
    hist = [x[1] for x in s[-156:]]
    pct = sum(h <= v for h in hist) / len(hist) * 100
    sc = 2 if pct >= 85 else 1 if pct >= 65 else -2 if pct <= 15 else -1 if pct <= 35 else 0
    return dict(series=s, value=v, vtxt=f'{v:+.1f}%', ctxt=f'3년 백분위 {pct:.0f}', z=None, score=sc,
                rule=f'3년 백분위 {pct:.0f} (85/65/35/15 기준, 높을수록 위험선호 포지션 확대)',
                sub='S&P500 E-mini 선물: 자산운용사 + 레버리지펀드 순매수 ÷ 미결제약정. 극단값은 과열(역발상) 신호로도 읽힘',
                src='CFTC TFF 13874A')


def ind_margin(R):
    s = [(m, v / 1000) for m, v in R['FINRA']]                # 백만 → 십억 달러
    c, z = zchg(s, 3, 'pct')
    yoy = (s[-1][1] / s[-13][1] - 1) * 100 if len(s) > 13 else None
    return dict(series=s, value=s[-1][1], vtxt=money(s[-1][1]), ctxt=f'3개월 {c:+.1f}%' + (f' · 1년 {yoy:+.1f}%' if yoy is not None else ''),
                z=z, score=z_score(z, 1), rule=f'3개월 증가율 z{zt(z)} (늘수록 레버리지 확대 = 확장)', src='FINRA 증거금 통계')


# (번호, id, 이름, 그룹, 주기, 함수, 가중치, 필요한 원본, 읽는 법)
SPEC = [
    (1,  'netliq',  '연준 순유동성',            'cb',   'W', ind_netliq,  1.0, ['WALCL', 'WTREGEN', 'RRPONTSYD'], '연준이 시장에 실제로 풀어 둔 돈. 늘면 위험자산에 우호적'),
    (9,  'm2',      '미국 M2 (글로벌 M2 대용)',  'cb',   'M', ind_m2,      1.0, ['M2SL'], '통화량. 방향만 참고 (BTC와의 시차는 일정하지 않음)'),
    (10, 'reserves', '은행 지급준비금',          'cb',   'W', ind_reserves, 1.0, ['WRESBAL'], '은행의 현금 여력. 줄면 단기자금 시장이 빡빡해짐'),
    (11, 'cb',      '주요 중앙은행 자산 (ECB+BoJ)', 'cb', 'M', ind_cb,      1.0, ['ECBASSETSW', 'JPNASSETS', 'DEXUSEU', 'DEXJPUS'], '연준 밖의 유동성 공급'),
    (2,  'dxy',     '달러 인덱스',               'rate', 'D', ind_dxy,     1.0, ['DXY|DTWEXBGS'], '달러 강세는 글로벌 달러 유동성 축소'),
    (3,  'us10',    '미국 10년물 금리',          'rate', 'D', ind_us10,    1.0, ['DGS10'], '할인율. 급등하면 위험자산 부담'),
    (4,  'us2',     '미국 2년물 금리',           'rate', 'D', ind_us2,     1.0, ['DGS2'], '금리 인하·인상 기대를 가장 빨리 반영'),
    (7,  'jpy',     '엔달러 (USDJPY)',           'rate', 'D', ind_jpy,     0.5, ['JPY|DEXJPUS'], '엔 급강세는 엔캐리 청산 위험'),
    (12, 'ratediff', '금리 차 (미국 − 독·일)',   'rate', 'M', ind_ratediff, 0.5, ['DGS10', 'IRLTLT01DEM156N', 'IRLTLT01JPM156N'], '자본이 어느 통화로 이동하는지'),
    (14, 'real',    '실질금리 (TIPS 10년)',      'rate', 'D', ind_real,    1.0, ['DFII10'], '금·크립토에 특히 민감'),
    (15, 'curve',   '장단기 금리차 (10Y−2Y)',    'rate', 'D', ind_curve,   0.5, ['T10Y2Y'], '경기 기대와 정책 기조'),
    (5,  'hy',      '하이일드 스프레드',          'risk', 'D', ind_hy,      1.0, ['BAMLH0A0HYM2'], '신용시장 스트레스. 벌어지면 위험 회피'),
    (6,  'vix',     'VIX',                       'risk', 'D', ind_vix,     1.0, ['VIX|VIXCLS'], '주식 변동성(공포)'),
    (13, 'sofr',    'SOFR − IORB · 상설레포',    'risk', 'D', ind_sofr,    1.0, ['SOFR', 'IORB', 'RPONTSYD'], '단기자금이 막히는 신호'),
    (16, 'move',    'MOVE (채권 변동성)',         'risk', 'D', ind_move,    1.0, ['MOVE'], '이게 튀면 시장 전체가 흔들림'),
    (17, 'nfci',    '금융여건지수 (NFCI)',        'risk', 'W', ind_nfci,    1.0, ['NFCI'], '금융 환경 종합 점수'),
    (8,  'stable',  '스테이블코인 시가총액',      'flow', 'D', ind_stable,  1.0, ['STABLE'], '크립토 대기 자금'),
    (18, 'mmf',     '머니마켓펀드 (리테일)',      'flow', 'W', ind_mmf,     0.5, ['WRMFNS'], '현금 대기 자금의 크기'),
    (19, 'cot',     'CFTC 포지션 (S&P500)',      'flow', 'W', ind_cot,     0.5, ['COT'], '선물 투기·기관 자금의 쏠림'),
    (20, 'margin',  '증거금 부채 (FINRA)',        'flow', 'M', ind_margin,  1.0, ['FINRA'], '주식 레버리지'),
]
STALE_DAYS = {'D': 6, 'W': 16, 'M': 75}      # 이보다 오래되면 '지연' 표시 (발표 지연 감안)
FREQ = {'D': '일간', 'W': '주간', 'M': '월간'}

FRED_IDS = ['WALCL', 'WTREGEN', 'RRPONTSYD', 'M2SL', 'WRESBAL', 'ECBASSETSW', 'JPNASSETS', 'DEXUSEU', 'DEXJPUS',
            'DTWEXBGS', 'DGS10', 'DGS2', 'IRLTLT01DEM156N', 'IRLTLT01JPM156N', 'DFII10', 'T10Y2Y',
            'BAMLH0A0HYM2', 'VIXCLS', 'SOFR', 'IORB', 'RPONTSYD', 'NFCI', 'WRMFNS']
OTHER = {'DXY': lambda: yahoo('DX-Y.NYB'), 'VIX': lambda: yahoo('^VIX'), 'MOVE': lambda: yahoo('^MOVE'),
         'JPY': lambda: yahoo('JPY=X'), 'STABLE': stables, 'COT': cot, 'FINRA': finra}


def collect():
    R, err = {}, {}
    print('FRED 방식:', 'API 키' if FRED_KEY else 'CSV (키 없음)')
    with ThreadPoolExecutor(3) as fx, ThreadPoolExecutor(4) as ox:
        futs = {k: fx.submit(lambda k=k: fred(k)) for k in FRED_IDS}
        futs.update({k: ox.submit(f) for k, f in OTHER.items()})
        for k, f in futs.items():
            try:
                R[k] = f.result()
            except Exception as e:
                err[k] = f'{type(e).__name__}: {e}'[:200]
    return R, err


def build(R, err, now):
    inds = []
    for no, iid, name, grp, fq, fn, w, need, read in SPEC:
        miss = [n for n in need if not any(R.get(x) for x in n.split('|'))]
        base = dict(no=no, id=iid, name=name, group=grp, freq=fq, freq_txt=FREQ[fq], weight=w, read=read)
        if miss:
            base.update(ok=False, err='데이터 없음: ' + ', '.join(f'{m} ({err.get(m.split("|")[0], "실패")})' for m in miss))
            inds.append(base)
            continue
        try:
            o = fn(R)
        except Exception as e:
            base.update(ok=False, err=f'계산 실패: {type(e).__name__}: {e}'[:200])
            inds.append(base)
            continue
        s = o.pop('series')
        asof = s[-1][0]
        if fq == 'M':                                  # 월간 시리즈 날짜는 그 달의 1일 → 표시는 'YYYY-MM'
            asof_txt = asof.strftime('%Y-%m')
            age = (now.date() - month_end(asof)).days
        else:
            asof_txt = asof.isoformat()
            age = (now.date() - asof).days
        base.update(o, ok=True, tier=TIER[o['score']], asof=asof_txt, age=age, stale=age > STALE_DAYS[fq],
                    spark=spark(s, 1100 if fq == 'M' else 400), value=round(o['value'], 6),
                    z=None if o.get('z') is None else round(o['z'], 2))
        inds.append(base)

    def comp(items):
        ok = [x for x in items if x.get('ok')]
        if not ok:
            return None
        sw = sum(x['weight'] for x in ok)
        v = sum(x['weight'] * x['score'] for x in ok) / sw
        t = 2 if v >= 1.0 else 1 if v >= 0.35 else -2 if v <= -1.0 else -1 if v <= -0.35 else 0
        cnt = {TIER[k]: sum(1 for x in ok if x['score'] == k) for k in TIER}
        return dict(score=round(v, 3), tier=TIER[t], level=t, n=len(ok), total=len(items), count=cnt)

    groups = [dict(id=g, name=nm, **(comp([x for x in inds if x['group'] == g]) or {'n': 0})) for g, nm in GROUPS]
    return dict(updated=now.isoformat(timespec='seconds'), composite=comp(inds), groups=groups,
                indicators=inds, errors=err,
                method=dict(z1=Z1, z2=Z2, comp_cut=[-1.0, -0.35, 0.35, 1.0], tiers=[TIER[k] for k in (2, 1, 0, -1, -2)]))


def save_history(out):
    try:
        with open(HIST) as f:
            h = json.load(f)
    except Exception:
        h = []
    if out['composite']:
        row = [out['updated'][:13] + ':00', out['composite']['score']] + [g.get('score') for g in out['groups']]
        if h and h[-1][0] == row[0]:
            h[-1] = row
        else:
            h.append(row)
    h = h[-HIST_KEEP:]
    with open(HIST, 'w') as f:
        json.dump(h, f, separators=(',', ':'))
    return h


def main():
    now = dt.datetime.now(UTC)
    R, err = collect()
    for k, e in err.items():
        print(f'  ✗ {k}: {e}', file=sys.stderr)
    out = build(R, err, now)
    os.makedirs(os.path.dirname(OUT) or '.', exist_ok=True)
    h = save_history(out)
    out['history'] = h[-24 * 120:]              # 페이지는 이 파일 하나만 받으면 되게 최근 120일치를 같이 넣음
    with open(OUT, 'w') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    c = out['composite']
    ok = sum(1 for x in out['indicators'] if x.get('ok'))
    print(f'지표 {ok}/{len(SPEC)}개 · 종합 {c["tier"] if c else "—"} ({c["score"] if c else "—"}) · 실패 원본 {len(err)}개')
    if ok < len(SPEC) // 2:
        sys.exit(1)                             # 절반 이상 실패면 저장은 했지만 Actions에 빨간불로 알림


if __name__ == '__main__':
    main()
