import os
import re
import sys
import time
import random
import sqlite3
from datetime import datetime, timedelta

import requests
import paramiko
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException
from webdriver_manager.chrome import ChromeDriverManager

from logger import BatchLogger
from settings import config

logger = None
if config.PROFILE_NAME == "real":
    logger = BatchLogger(
        config.LOG_FOLDER_BASE + "/", use_console_handler=False
    ).get_logger()
else:
    logger = BatchLogger(config.LOG_FOLDER_BASE + "/").get_logger()

# --------------------------------------------------------------------------
# 재시도 / 차단 대응 설정
# --------------------------------------------------------------------------
REQUEST_TIMEOUT = 30  # 목록(requests) 요청 타임아웃(초)
LIST_RETRY_WAITS = [
    30,
    60,
    120,
    300,
]  # 목록 요청 실패 시 재시도 전 대기(초). 최초 1회 + 4회 재시도
PAGE_LOAD_TIMEOUT = 30  # 상세 페이지 driver.get 타임아웃(초)
DETAIL_WAIT_SEC = 10  # 상세 페이지 h1 대기(초)
DETAIL_DELAY_RANGE = (0.8, 1.8)  # 상세 요청 사이 랜덤 간격(초)
CONSECUTIVE_FAIL_LIMIT = 5  # 상세 페이지 연속 실패 허용치
COOLDOWN_WAITS = [60, 180, 600]  # 연속 실패 시 쉬는 시간(초). 다 쓰고도 실패하면 중단
BLOCK_COOLDOWN_MIN = (
    30  # 차단 판단 후, 이 시간(분) 동안은 재실행해도 서버에 요청하지 않음
)

# 종료 코드
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2

LIST_URL = "https://kind.krx.co.kr/disclosure/details.do"
LIST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/90.0.4430.212 Safari/537.36",
    "Content-Type": "application/x-www-form-urlencoded",
}

# 전역 변수
driver = None
one_time_log = False
session = requests.Session()


class KindBlockedError(Exception):
    """KIND 서버가 정상 응답을 주지 않아 더 진행하면 안 되는 상황(차단/점검/장애)"""


# --------------------------------------------------------------------------
# 차단 마커: 차단으로 판단되면 일정 시간 동안 재실행해도 서버를 두드리지 않는다
# --------------------------------------------------------------------------
def _block_marker_path():
    return os.path.join(config.DATA_FOLDER, "kindscrap.blocked")


def check_block_marker():
    """차단 대기 중이면 해제 시각(datetime)을, 아니면 None을 반환"""
    path = _block_marker_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            until = datetime.fromisoformat(f.read().strip())
    except Exception:
        os.remove(path)
        return None
    if datetime.now() < until:
        return until
    os.remove(path)
    return None


def write_block_marker(minutes=BLOCK_COOLDOWN_MIN):
    until = datetime.now() + timedelta(minutes=minutes)
    os.makedirs(config.DATA_FOLDER, exist_ok=True)
    with open(_block_marker_path(), "w", encoding="utf-8") as f:
        f.write(until.isoformat(timespec="seconds"))
    return until


def _snippet(text, length=300):
    return " ".join((text or "").split())[:length]


def _save_error_body(text, tag):
    """비정상 응답 본문을 파일로 남겨 원인 확인에 사용"""
    try:
        os.makedirs(config.LOG_FOLDER_BASE, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(config.LOG_FOLDER_BASE, f"kind_error_{tag}_{ts}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text or "")
        return path
    except Exception:
        return None


# --------------------------------------------------------------------------
# SFTP
# --------------------------------------------------------------------------
def sftp_upload_files(filenames):
    """여러 개의 파일을 SFTP 서버에 업로드하는 함수"""
    SFTP_HOST = config.SFTP_HOST
    SFTP_PORT = int(config.SFTP_PORT)
    SFTP_USER = config.SFTP_USER
    SFTP_PASS = config.SFTP_PASS
    SFTP_REMOTE_DIR = config.SFTP_REMOTE_DIR

    try:
        transport = paramiko.Transport((SFTP_HOST, SFTP_PORT))
        transport.connect(username=SFTP_USER, password=SFTP_PASS)
        sftp = paramiko.SFTPClient.from_transport(transport)
        sftp.chdir(SFTP_REMOTE_DIR)

        for local_file in filenames:
            remote_file = os.path.basename(local_file)
            sftp.put(local_file, f"{SFTP_REMOTE_DIR}/{remote_file}")
            logger.info(f"✅ 업로드 완료: {remote_file}")

        sftp.close()
        transport.close()
        return True
    except Exception:
        logger.exception("❌ 업로드 실패")
        return False


# --------------------------------------------------------------------------
# SQLite
# --------------------------------------------------------------------------
def create_sqlite_db(frdate, todate, fresh=False):
    """
    SQLite 데이터베이스 생성 및 테이블 생성
    :param fresh: True면 기존 DB를 지우고 새로 만든다.
                  False(기본)면 기존 DB를 이어서 사용해 이미 넣은 공시는 건너뛴다.
    """
    create_table_sql = """
    CREATE TABLE IF NOT EXISTS kind_ca (
        cd TEXT PRIMARY KEY,
        title TEXT,
        company_name TEXT,
        date_time TEXT,
        chechulin TEXT,
        uploader TEXT,
        stkcode TEXT,
        content TEXT,
        textonly TEXT,
        insert_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """
    frdate = frdate.replace("-", "")
    todate = todate.replace("-", "")
    data_folder = config.DATA_FOLDER
    os.makedirs(data_folder, exist_ok=True)
    db_name = f"{data_folder}/kindscrap_{frdate}_{todate}.sqlite3"

    if os.path.exists(db_name):
        if fresh:
            os.remove(db_name)
            logger.info(f"기존 DB 파일 삭제(fresh): {db_name}")
        else:
            logger.info(f"기존 DB 파일 이어서 사용: {db_name}")

    conn = sqlite3.connect(db_name)
    try:
        conn.execute(create_table_sql)
        conn.commit()
        logger.info(f"Database and table ready: {db_name}")
    except sqlite3.Error as e:
        logger.error(f"Error creating table: {e}")
    finally:
        conn.close()

    return db_name


def is_exists_in_table(conn, cd):
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM kind_ca WHERE cd = ? LIMIT 1", (cd,))
    return cursor.fetchone() is not None


def count_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM kind_ca").fetchone()[0]


def insert_to_table(conn, dict_data, content, textonly):
    insert_sql = """
    INSERT OR IGNORE INTO kind_ca (cd, title, company_name, date_time, chechulin, uploader, stkcode)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    """
    try:
        cursor = conn.cursor()
        cursor.execute(
            insert_sql,
            (
                dict_data["cd"],
                dict_data["title"],
                dict_data["company_name"],
                dict_data["date_time"],
                dict_data["chechulin"],
                dict_data["uploader"],
                dict_data["stkcode"],
            ),
        )
        conn.commit()
        logger.info(
            f"Inserted: {dict_data['cd']}:{dict_data['date_time']}, {dict_data['title']}, {dict_data['company_name']}, {dict_data['chechulin']}"
        )
        return True
    except sqlite3.Error as e:
        logger.error(f"Error inserting data: {e}")
        return False


def get_uploader_stkcode(company_info):
    """
    company_info를 uploader와 stkcode로 분리
    :param company_info: "유가증권" 또는 "롯데 (002345)"와 같은 문자열
    """
    match = re.match(r"^(.*?)\s*\(([^)]+)\)$", company_info)
    if match:
        return match.group(1).strip(), match.group(2)
    return company_info, None


# --------------------------------------------------------------------------
# WebDriver
# --------------------------------------------------------------------------
def get_driver():
    """Selenium WebDriver를 초기화하거나 이미 초기화된 드라이버를 반환"""
    global driver
    if driver is None:
        options = webdriver.ChromeOptions()
        options.add_argument("--headless")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        driver = webdriver.Chrome(
            service=Service(ChromeDriverManager().install()), options=options
        )
        # driver.get()이 무한정 멈추지 않도록
        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    return driver


def reset_driver():
    """브라우저 상태가 꼬였을 수 있으므로 종료 후 다음 호출 때 새로 띄운다"""
    global driver
    if driver is not None:
        try:
            driver.quit()
        except Exception:
            pass
        driver = None


def _page_hint(drv):
    """실패 시 현재 페이지 상태(제목/URL)를 로그용으로 추출"""
    try:
        return f"title='{_snippet(drv.title, 80)}', url={drv.current_url}"
    except Exception:
        return "page info unavailable"


# --------------------------------------------------------------------------
# 목록 조회
# --------------------------------------------------------------------------
def _post_list(data):
    """
    목록 POST 요청. 실패하면 대기 후 재시도하고,
    끝내 실패하면 KindBlockedError를 던진다.
    """
    attempts = len(LIST_RETRY_WAITS) + 1
    last_err = None
    for i in range(attempts):
        try:
            resp = session.post(
                LIST_URL, headers=LIST_HEADERS, data=data, timeout=REQUEST_TIMEOUT
            )
            if resp.status_code == 200:
                return resp
            saved = _save_error_body(resp.text, f"list_http{resp.status_code}")
            last_err = (
                f"HTTP {resp.status_code}, body='{_snippet(resp.text)}', saved={saved}"
            )
        except requests.RequestException as e:
            last_err = f"{type(e).__name__}: {e}"

        if i < attempts - 1:
            wait = LIST_RETRY_WAITS[i]
            logger.warning(
                f"목록 요청 실패({i + 1}/{attempts}) page={data['pageIndex']}: {last_err} → {wait}초 후 재시도"
            )
            time.sleep(wait)

    raise KindBlockedError(
        f"목록 요청 {attempts}회 모두 실패 page={data['pageIndex']}: {last_err}"
    )


def getGoSiList(frDate, toDate, pageIndex):
    global one_time_log

    data = {
        "method": "searchDetailsSub",
        "currentPageSize": 100,
        "pageIndex": pageIndex,
        "orderMode": 1,
        "orderStat": "D",
        "forward": "details_sub",
        "disclosureType01": "",
        "disclosureType02": "",
        "disclosureType03": "",
        "disclosureType04": "",
        "disclosureType05": "",
        "disclosureType06": "",
        "disclosureType07": "",
        "disclosureType08": "",
        "disclosureType09": "",
        "disclosureType10": "",
        "disclosureType11": "",
        "disclosureType13": "",
        "disclosureType14": "",
        "disclosureType20": "",
        "pDisclosureType01": "",
        "pDisclosureType02": "",
        "pDisclosureType03": "",
        "pDisclosureType04": "",
        "pDisclosureType05": "",
        "pDisclosureType06": "",
        "pDisclosureType07": "",
        "pDisclosureType08": "",
        "pDisclosureType09": "",
        "pDisclosureType10": "",
        "pDisclosureType11": "",
        "pDisclosureType13": "",
        "pDisclosureType14": "",
        "pDisclosureType20": "",
        "searchCodeType": "",
        "repIsuSrtCd": "",
        "allRepIsuSrtCd": "",
        "oldSearchCorpName": "",
        "disclosureType": "",
        "disTypevalue": "",
        "reportNm": "",
        "reportCd": "",
        "searchCorpName": "",
        "business": "",
        "marketType": "",
        "settlementMonth": "",
        "securities": "",
        "submitOblgNm": "",
        "enterprise": "",
        "fromDate": frDate,
        "toDate": toDate,
        "reportNmTemp": "",
        "reportNmPop": "",
        "bfrDsclsType": "on",
    }

    # 실패 시 재시도, 끝내 실패하면 KindBlockedError
    # (예전에는 여기서 {}를 반환해 호출부의 data["list"]에서 KeyError: 'list'가 났음)
    response = _post_list(data)
    soup = BeautifulSoup(response.text, "html.parser")

    result_list = []
    for tr in soup.find_all("tr"):
        key_td = tr.find("td", class_="first txc")
        if not key_td:
            continue
        tds = tr.find_all("td")
        if len(tds) < 5:
            continue
        key = key_td.get_text(strip=True)

        # 행마다 초기화 (예전에는 앞 행의 title/cd가 남아 잘못 들어갈 수 있었음)
        title, cd = None, None
        a_tag = tr.find("a", href="#viewer")
        if a_tag:
            title = a_tag.find_parent("td").get_text(strip=True)
            onclick_value = a_tag.get("onclick", "")
            if "openDisclsViewer" in onclick_value:
                cd_start = onclick_value.find("'") + 1
                cd_end = onclick_value.find("'", cd_start)
                cd = onclick_value[cd_start:cd_end]

        if not cd:
            logger.warning(f"공시번호(cd)를 찾지 못한 행 건너뜀: key={key}")
            continue

        result_list.append(
            {
                "key": key,
                "title": title,
                "cd": cd,
                "date_time": tds[1].get_text(strip=True),
                "company_name": tds[2].get_text(strip=True),
                "chechulin": tds[4].get_text(strip=True),
            }
        )

    total_count = 0
    total_page_count = 0
    info_div = soup.find("div", class_="info type-00")
    if info_div:
        em = info_div.find("em")
        if em:
            total_count = int(em.get_text(strip=True).replace(",", ""))
        match = re.search(r"/\s*(\d+)", info_div.get_text())
        total_page_count = int(match.group(1)) if match else 0
    elif not result_list:
        # 200이지만 목록 형식이 아닌 응답(점검 안내, 차단 페이지 등) 가능성
        saved = _save_error_body(response.text, "list_unexpected")
        logger.warning(
            f"목록 응답에 건수/목록이 없음 page={pageIndex}: body='{_snippet(response.text)}', saved={saved}"
        )

    if not one_time_log:
        logger.info(f"전체 건수: {total_count}, 전체 페이지 수: {total_page_count}")
        one_time_log = True

    return {
        "total_count": total_count,
        "total_page_count": total_page_count,
        "list": result_list,
    }


# --------------------------------------------------------------------------
# 상세 조회
# --------------------------------------------------------------------------
def fetch_detail(conn, dict_data):
    """
    상세 페이지에서 제출인/종목코드를 읽어 DB에 넣는다.
    :return: 성공 True, 실패 False
    """
    key = dict_data["key"]
    cd = dict_data["cd"]
    drv = get_driver()
    url = f"https://kind.krx.co.kr/common/disclsviewer.do?method=search&acptno={cd}&docno=&viewerhost=&viewerport="

    try:
        drv.get(url)
        h1_element = WebDriverWait(drv, DETAIL_WAIT_SEC).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "h1.ttl.type-99.fleft"))
        )
        uploader, stkcode = get_uploader_stkcode(h1_element.text)
        dict_data["uploader"] = uploader
        dict_data["stkcode"] = stkcode

        if is_exists_in_table(conn, cd):
            return True
        return insert_to_table(conn, dict_data, None, None)

    except TimeoutException:
        logger.error(
            f"FAIL-{key}-{cd}: 상세 페이지가 시간 안에 로드되지 않음 ({_page_hint(drv)})"
        )
        return False
    except WebDriverException as e:
        logger.error(f"FAIL-{key}-{cd}: WebDriver 오류 - {type(e).__name__}: {e.msg}")
        reset_driver()  # 브라우저가 죽었거나 꼬였을 수 있음
        return False
    except Exception:
        logger.exception(f"FAIL-{key}-{cd}: 상세 처리 중 예상치 못한 오류")
        return False


class DetailFetcher:
    """
    상세 조회 + 연속 실패 관리
    - 연속 CONSECUTIVE_FAIL_LIMIT건 실패하면 COOLDOWN_WAITS만큼 쉬고 브라우저를 새로 띄운다
    - 쉬고 난 뒤 첫 건이 또 실패하면 바로 다음(더 긴) 휴식으로 넘어간다
    - 휴식을 모두 써도 회복이 안 되면 KindBlockedError로 중단
    - 실패한 건은 모아뒀다가 마지막에 한 번 더 시도
    """

    def __init__(self, conn):
        self.conn = conn
        self.consecutive_fail = 0
        self.cooldown_round = 0
        self.failed = []
        self.inserted = 0

    def process(self, item):
        if is_exists_in_table(self.conn, item["cd"]):
            return

        time.sleep(random.uniform(*DETAIL_DELAY_RANGE))

        if fetch_detail(self.conn, item):
            self.inserted += 1
            self.consecutive_fail = 0
            self.cooldown_round = 0
            return

        self.failed.append(item)
        self.consecutive_fail += 1
        if self.consecutive_fail < CONSECUTIVE_FAIL_LIMIT:
            return

        if self.cooldown_round >= len(COOLDOWN_WAITS):
            raise KindBlockedError(
                f"상세 페이지 연속 실패가 휴식({sum(COOLDOWN_WAITS)}초) 후에도 계속됨"
            )

        wait = COOLDOWN_WAITS[self.cooldown_round]
        logger.warning(
            f"상세 페이지 {self.consecutive_fail}건 연속 실패 → 브라우저 재시작 후 {wait}초 휴식 "
            f"({self.cooldown_round + 1}/{len(COOLDOWN_WAITS)})"
        )
        reset_driver()
        time.sleep(wait)
        self.cooldown_round += 1
        # 휴식 후 첫 건이 또 실패하면 바로 다음 휴식 단계로
        self.consecutive_fail = CONSECUTIVE_FAIL_LIMIT - 1

    def retry_failed(self):
        if not self.failed:
            return
        items = self.failed
        self.failed = []
        logger.info(f"실패했던 {len(items)}건 재시도")
        self.consecutive_fail = 0
        for item in items:
            self.process(item)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(frdate, todate, page_index, fresh=False):
    """
    :return: (db_name, 끝내 실패한 항목 리스트)
    """
    db_name = create_sqlite_db(frdate, todate, fresh)
    conn = sqlite3.connect(db_name)
    fetcher = DetailFetcher(conn)

    try:
        before = count_rows(conn)
        if before:
            logger.info(f"기존 DB에 {before}건 있음 → 이 건들은 건너뜀")

        if page_index == "all":
            page = 1
            while True:
                data = getGoSiList(frdate, todate, page)
                if not data["list"]:
                    break
                for item in data["list"]:
                    fetcher.process(item)
                page += 1
                if page > data["total_page_count"]:
                    break
        else:
            data = getGoSiList(frdate, todate, int(page_index))
            for item in data["list"]:
                fetcher.process(item)

        fetcher.retry_failed()

        total = count_rows(conn)
        logger.info(
            f"수집 요약: 이번 실행 신규 {fetcher.inserted}건, DB 총 {total}건, 실패 {len(fetcher.failed)}건"
        )
        if fetcher.failed:
            logger.warning(
                "끝내 실패한 공시번호: " + ", ".join(i["cd"] for i in fetcher.failed)
            )
    finally:
        conn.close()
        logger.info("Closing DB connection")

    return db_name, fetcher.failed


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        print("사용법: python kindscrap.py <frdate> <todate> <page_index> [fresh]")
        print("\texample 1페이지: python kindscrap.py 2024-11-20 2024-12-20 1")
        print("\texample all: python kindscrap.py 2024-11-20 2024-12-20 all")
        print(
            "\texample 새로 수집: python kindscrap.py 2024-11-20 2024-12-20 all fresh"
        )
        sys.exit(EXIT_ERROR)

    frdate, todate, page_index = sys.argv[1], sys.argv[2], sys.argv[3]
    fresh = len(sys.argv) == 5 and sys.argv[4].lower() == "fresh"
    exit_code = EXIT_OK

    try:
        logger.info("--------------------------------------------------")
        logger.info("Kind Scrap Start")
        logger.info("--------------------------------------------------")

        blocked_until = check_block_marker()
        if blocked_until:
            # 서버에 요청하지 않고 바로 종료 (재실행이 잦아도 서버를 두드리지 않음)
            logger.warning(
                f"KIND 차단 대기 중 → {blocked_until:%H:%M:%S}까지 실행 건너뜀"
            )
            exit_code = EXIT_BLOCKED
        else:
            db_name, failed = main(frdate, todate, page_index, fresh)
            logger.info(f"{db_name} SFTP로 전송시작")
            if sftp_upload_files([db_name]):
                logger.info(f"{db_name} SFTP로 전송완료")
            else:
                exit_code = EXIT_ERROR

    except KindBlockedError as e:
        until = write_block_marker()
        logger.error(
            f"❌ KIND 서버 응답 이상으로 중단: {e} → {until:%H:%M:%S}까지 재실행 시 요청하지 않음. "
            f"수집한 데이터는 DB에 남아 있어 다음 실행 때 이어서 진행"
        )
        exit_code = EXIT_BLOCKED
    except Exception:
        logger.exception("❌ Error")
        exit_code = EXIT_ERROR
    finally:
        if driver:
            reset_driver()
            logger.info("Closing WebDriver")
        logger.info("--------------------------------------------------")
        logger.info("Kind Scrap End")
        logger.info("--------------------------------------------------")

    sys.exit(exit_code)
