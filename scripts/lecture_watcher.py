"""Automation utilities for monitoring the USTC graduate lecture system.

This module logs into the CAS portal, fetches the lecture selection table,
compares it with a local cache, and notifies the user when new lectures are
available.  The implementation is intentionally configurable so that
credentials and delivery channels can be injected at runtime (for example via
environment variables or an external YAML file).

The script can be executed directly; see the module level ``main`` function for
command line usage.
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import sys
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


CAS_LOGIN_URL = (
    "https://id.ustc.edu.cn/cas/login?service="
    "http:%2F%2Fyjs1.ustc.edu.cn%2Fgsapp%2Fsys%2Fyjsemaphome%2Fportal%2Findex.do%3FforceCas%3D1"
)
PORTAL_HOME_URL = (
    "https://yjs1.ustc.edu.cn/gsapp/sys/yjsrzfwapp/dbLogin/main.do"
)
REPORT_LIST_URL = (
    "https://yjs1.ustc.edu.cn/gsapp/sys/yjsapplxyjsrzfw/xshdgl/xshdList.do"
)


@dataclass
class LectureWatcherConfig:
    """Runtime configuration for the watcher."""

    username: str = field(default_factory=lambda: os.getenv("USTC_USERNAME", ""))
    password: str = field(default_factory=lambda: os.getenv("USTC_PASSWORD", ""))
    poll_interval: int = field(
        default_factory=lambda: int(os.getenv("LECTURE_POLL_INTERVAL", "600"))
    )
    cache_path: Path = field(default_factory=lambda: Path("storage/lectures.json"))
    notify_email: Optional[str] = field(default_factory=lambda: os.getenv("LECTURE_NOTIFY_EMAIL"))
    smtp_server: Optional[str] = field(default_factory=lambda: os.getenv("LECTURE_SMTP_SERVER"))
    smtp_port: int = field(default_factory=lambda: int(os.getenv("LECTURE_SMTP_PORT", "587")))
    smtp_username: Optional[str] = field(default_factory=lambda: os.getenv("LECTURE_SMTP_USERNAME"))
    smtp_password: Optional[str] = field(default_factory=lambda: os.getenv("LECTURE_SMTP_PASSWORD"))

    def validate(self) -> None:
        if not self.username or not self.password:
            raise ValueError(
                "USTC_USERNAME and USTC_PASSWORD must be provided via the environment "
                "or configuration file."
            )
        if self.notify_email and not self.smtp_server:
            raise ValueError(
                "Notification email configured but no SMTP server provided. Set "
                "LECTURE_SMTP_SERVER."
            )


class LectureCache:
    """Simple JSON cache for lecture metadata."""

    def __init__(self, path: Path):
        self.path = path
        self._data: Dict[str, Dict[str, str]] = {}
        if path.exists():
            try:
                self._data = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                logger.warning("Cache file %s is corrupted; starting fresh", path)
        else:
            if not path.parent.exists():
                path.parent.mkdir(parents=True, exist_ok=True)

    def get(self) -> Dict[str, Dict[str, str]]:
        return self._data

    def save(self) -> None:
        self.path.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")

    def update(self, lectures: Iterable[Dict[str, str]]) -> None:
        for lecture in lectures:
            identifier = lecture["id"]
            self._data[identifier] = lecture
        self.save()


class CASClient:
    """Handle authentication against the CAS endpoint."""

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()

    def login(self, username: str, password: str) -> None:
        logger.debug("Fetching CAS login page")
        resp = self.session.get(CAS_LOGIN_URL)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        payload = {}
        for inp in soup.select("form input"):
            name = inp.get("name")
            if not name:
                continue
            value = inp.get("value", "")
            payload[name] = value

        payload.update({"username": username, "password": password})
        logger.debug("Posting credentials to CAS")
        post_resp = self.session.post(CAS_LOGIN_URL, data=payload)
        post_resp.raise_for_status()
        if "登录失败" in post_resp.text or "Invalid" in post_resp.text:
            raise RuntimeError("CAS login failed; please check credentials.")
        logger.info("Authenticated to CAS successfully")

    def ensure_portal_session(self) -> None:
        logger.debug("Ensuring portal session is established")
        resp = self.session.get(PORTAL_HOME_URL)
        resp.raise_for_status()
        logger.debug("Portal session ready")


class LectureWatcher:
    def __init__(self, config: LectureWatcherConfig):
        self.config = config
        self.cache = LectureCache(config.cache_path)
        self.client = CASClient()

    def authenticate(self) -> None:
        self.client.login(self.config.username, self.config.password)
        self.client.ensure_portal_session()

    def fetch_lecture_page(self) -> str:
        logger.debug("Fetching lecture list page")
        resp = self.client.session.get(REPORT_LIST_URL, params={"pageSize": 200})
        resp.raise_for_status()
        return resp.text

    @staticmethod
    def parse_lectures(html: str) -> List[Dict[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        table = soup.find("table")
        if table is None:
            logger.error("Failed to locate lecture table in the HTML page")
            raise RuntimeError("Lecture table not found; site layout may have changed.")
        lectures: List[Dict[str, str]] = []
        headers = [th.get_text(strip=True) for th in table.select("thead th")]
        for row in table.select("tbody tr"):
            cells = [td.get_text(strip=True) for td in row.find_all("td")]
            if not cells:
                continue
            lecture = {
                "id": row.get("data-id") or cells[0],
                "title": cells[1] if len(cells) > 1 else cells[0],
                "speaker": cells[2] if len(cells) > 2 else "",
                "time": cells[3] if len(cells) > 3 else "",
                "location": cells[4] if len(cells) > 4 else "",
                "raw": dict(zip(headers, cells)) if headers else {},
            }
            lectures.append(lecture)
        return lectures

    def diff_lectures(self, new_lectures: Iterable[Dict[str, str]]) -> List[Dict[str, str]]:
        old = self.cache.get()
        new_items = []
        for lecture in new_lectures:
            identifier = lecture["id"]
            if identifier not in old or old[identifier] != lecture:
                new_items.append(lecture)
        return new_items

    def notify(self, lectures: Iterable[Dict[str, str]]) -> None:
        lectures = list(lectures)
        if not lectures:
            return
        message_lines = ["Detected new or updated lectures:"]
        for lecture in lectures:
            message_lines.append(
                f"- {lecture['title']} ({lecture['time']}) at {lecture['location']}"
            )
        message = "\n".join(message_lines)
        logger.info(message)

        if self.config.notify_email:
            self._send_email_notification(message)

    def _send_email_notification(self, message: str) -> None:
        assert self.config.notify_email
        if not self.config.smtp_server:
            logger.error("Cannot send email without SMTP server configuration")
            return
        email = EmailMessage()
        email["Subject"] = "USTC Lecture Update"
        email["From"] = self.config.smtp_username or self.config.notify_email
        email["To"] = self.config.notify_email
        email.set_content(message)

        logger.debug("Connecting to SMTP server %s", self.config.smtp_server)
        with smtplib.SMTP(self.config.smtp_server, self.config.smtp_port) as client:
            client.starttls()
            if self.config.smtp_username and self.config.smtp_password:
                client.login(self.config.smtp_username, self.config.smtp_password)
            client.send_message(email)
        logger.info("Notification email sent to %s", self.config.notify_email)

    def run_once(self) -> None:
        html = self.fetch_lecture_page()
        lectures = self.parse_lectures(html)
        updates = self.diff_lectures(lectures)
        if updates:
            self.notify(updates)
            self.cache.update(lectures)
        else:
            logger.debug("No lecture updates detected")

    def watch(self) -> None:
        self.config.validate()
        self.authenticate()
        logger.info("Starting lecture watch loop with interval=%s seconds", self.config.poll_interval)
        while True:
            try:
                self.run_once()
            except Exception as exc:  # pylint: disable=broad-except
                logger.exception("Error during watch cycle: %s", exc)
            time.sleep(self.config.poll_interval)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()
    config = LectureWatcherConfig()
    try:
        config.validate()
    except ValueError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    watcher = LectureWatcher(config)
    try:
        watcher.watch()
    except KeyboardInterrupt:
        logger.info("Watcher stopped by user")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
