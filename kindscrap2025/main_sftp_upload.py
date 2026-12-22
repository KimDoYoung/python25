# main_sftp_upload.py
"""
모듈 설명:
    - kindscrap이 만든 sqlite3 파일을 SFTP 서버로 올리는 단독 프로그램 (sftp-upload.exe)
    - VPN을 켜고 목록을 수집한 뒤, 업로드만 따로 실행하기 위한 용도
    - 설정은 exe(또는 이 파일)와 같은 폴더의 .env.real에서 읽음

사용법:
    sftp-upload.exe                         DATA_FOLDER에서 가장 최근에 수정된 파일 1개
    sftp-upload.exe 2026-12-18 2026-12-18   해당 기간의 파일
    sftp-upload.exe all                     DATA_FOLDER의 모든 kindscrap_*.sqlite3
    sftp-upload.exe <파일> [<파일> ...]     지정한 파일 (경로 또는 DATA_FOLDER 안의 파일명)

종료 코드: 0 = 모두 성공, 1 = 실패
"""

import logging
import re
import socket
import sys
from datetime import datetime
from pathlib import Path

import paramiko
from dotenv import dotenv_values

CONNECT_TIMEOUT = 20  # 접속 타임아웃(초)
TRANSFER_TIMEOUT = 60  # 전송 중 응답이 없을 때 타임아웃(초)
FILE_PATTERN = "kindscrap_*.sqlite3"
REQUIRED_KEYS = (
    "DATA_FOLDER",
    "LOG_FOLDER_BASE",
    "SFTP_HOST",
    "SFTP_USER",
    "SFTP_PASS",
    "SFTP_REMOTE_DIR",
)

logger = logging.getLogger("sftp_upload")


class UploadError(Exception):
    """사용자에게 메시지만 보여주면 되는 오류"""


def load_config():
    # PyInstaller onefile은 임시폴더에 풀리므로 __file__이 아닌 exe 위치를 기준으로 한다
    program = sys.executable if getattr(sys, "frozen", False) else __file__
    env_path = Path(program).resolve().parent / ".env.real"
    if not env_path.is_file():
        raise UploadError(f"설정 파일이 없습니다: {env_path}")

    env = dotenv_values(env_path, encoding="utf-8")
    missing = [key for key in REQUIRED_KEYS if not env.get(key)]
    if missing:
        raise UploadError(f"{env_path}에 값이 없습니다: {', '.join(missing)}")
    return env


def setup_logger(log_folder):
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    folder = Path(log_folder)
    folder.mkdir(parents=True, exist_ok=True)
    log_file = folder / f"sftp_upload_{datetime.now():%Y_%m_%d}.log"
    for handler in (
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8"),
    ):
        handler.setFormatter(formatter)
        logger.addHandler(handler)


def select_files(args, data_folder):
    """명령행 인자에 따라 업로드할 파일 목록을 결정"""
    data_folder = Path(data_folder)

    if not args or args == ["all"]:
        files = sorted(data_folder.glob(FILE_PATTERN), key=lambda p: p.stat().st_mtime)
        if not files:
            raise UploadError(f"업로드할 파일이 없습니다: {data_folder / FILE_PATTERN}")
        return files if args else files[-1:]

    if len(args) == 2 and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", a) for a in args):
        frdate, todate = (a.replace("-", "") for a in args)
        args = [f"kindscrap_{frdate}_{todate}.sqlite3"]

    files = []
    for arg in args:
        # 절대경로면 data_folder / arg 는 arg 그대로가 된다
        found = next((p for p in (Path(arg), data_folder / arg) if p.is_file()), None)
        if found is None:
            raise UploadError(f"파일이 없습니다: {arg} (DATA_FOLDER: {data_folder})")
        files.append(found)
    return files


def upload(env, files):
    """파일들을 업로드하고 실패한 파일 목록을 반환"""
    host, port = env["SFTP_HOST"], int(env.get("SFTP_PORT") or 22)
    remote_dir = env["SFTP_REMOTE_DIR"].rstrip("/")

    logger.info(f"SFTP 접속: {host}:{port}")
    try:
        sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
    except OSError as e:
        raise UploadError(
            f"SFTP 서버에 연결할 수 없습니다 ({host}:{port}): {e} "
            "→ VPN이 켜져 있으면 끄고 다시 실행해 보세요."
        ) from e

    failed = []
    with sock, paramiko.Transport(sock) as transport:
        try:
            transport.connect(username=env["SFTP_USER"], password=env["SFTP_PASS"])
        except paramiko.AuthenticationException as e:
            raise UploadError(
                "SFTP 로그인 실패: .env.real의 SFTP_USER / SFTP_PASS를 확인하세요."
            ) from e

        with paramiko.SFTPClient.from_transport(transport) as sftp:
            sftp.get_channel().settimeout(TRANSFER_TIMEOUT)
            try:
                sftp.stat(remote_dir or "/")
            except FileNotFoundError as e:
                raise UploadError(f"서버에 폴더가 없습니다: {remote_dir}") from e

            for path in files:
                remote_path = f"{remote_dir}/{path.name}"
                try:
                    # put()은 전송 후 서버의 파일 크기까지 비교한다
                    sftp.put(str(path), remote_path)
                    logger.info(
                        f"업로드 완료: {path} → {remote_path} ({path.stat().st_size:,} bytes)"
                    )
                except Exception:
                    logger.exception(f"업로드 실패: {path}")
                    failed.append(path)
    return failed


def main(args):
    try:
        env = load_config()
        setup_logger(env["LOG_FOLDER_BASE"])
    except (UploadError, OSError) as e:
        print(f"오류: {e}")
        return 1

    try:
        files = select_files(args, env["DATA_FOLDER"])
        logger.info(f"업로드 대상 {len(files)}개: {', '.join(p.name for p in files)}")
        failed = upload(env, files)
    except UploadError as e:
        logger.error(e)
        return 1
    except Exception:
        logger.exception("업로드 중 오류 발생")
        return 1

    logger.info(f"업로드 종료: 성공 {len(files) - len(failed)}개, 실패 {len(failed)}개")
    return 1 if failed else 0


if __name__ == "__main__":
    # 콘솔 인코딩에 없는 문자가 있어도 중단되지 않도록 한다
    sys.stdout.reconfigure(errors="replace")
    if sys.argv[1:] in (["-h"], ["--help"]):
        print(__doc__)
        sys.exit(0)
    sys.exit(main(sys.argv[1:]))
