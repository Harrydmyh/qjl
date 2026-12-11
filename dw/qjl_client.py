"""Resilient Qunjielong API client with token expiry detection and structured logging."""
import os
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import QJL_GH_ID, QJL_TOKEN, QJL_UID, get_logger, live_credentials

BASE_URL = "https://apipro.qunjielong.com"
log = get_logger("qjl_dw.client")


class TokenExpiredError(RuntimeError):
    """Raised when QJL API returns code=403 (token invalid or expired)."""


class QJLClient:
    # 未显式传入时，每次读最新凭证（网页改 token 后无需重启）
    @property
    def token(self):
        return self._token or live_credentials()["token"] or QJL_TOKEN

    @property
    def uid(self):
        return self._uid or live_credentials()["uid"] or QJL_UID

    @property
    def gh_id(self):
        return self._gh_id or live_credentials()["gh_id"] or QJL_GH_ID

    def __init__(self, token: str | None = None, uid: str | None = None, gh_id: str | None = None):
        self._token, self._uid, self._gh_id = token, uid, gh_id
        self.session = requests.Session()
        # Server deployments normally connect directly; allow explicit QJL_PROXY if needed.
        self.session.trust_env = bool(os.getenv("QJL_USE_ENV_PROXY", ""))
        forced_proxy = os.getenv("QJL_PROXY", "").strip()
        if forced_proxy:
            self.session.proxies.update({"http": forced_proxy, "https": forced_proxy})

        retry = Retry(
            total=3,
            backoff_factor=1.0,
            status_forcelist=[502, 503, 504],
            allowed_methods=["GET", "POST"],
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=16)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def _headers(self, mini_route: str = "") -> dict:
        h = {
            "Host": "apipro.qunjielong.com",
            "Authorization": self.token,
            "appid": "wx059cd327295ab444",
            "client-version": "6.2.84",
            "companyid": "190",
            "content-type": "application/json",
            "device-type": "10",
            "feature-tag": "f0000",
            "scenecode": "1005",
            "uid": str(self.uid),
            "version": "3.0.0",
            "charset": "utf-8",
            "Referer": "https://servicewechat.com/wx059cd327295ab444/2326/page-frame.html",
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 12; SM-F926U Build/V417IR; wv) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0.0 Chrome/150.0.7871.189 "
                "Safari/537.36 XWEB/1500117 MMWEBSDK/20260604 MMWEBID/1213 "
                "MicroMessenger/8.0.77.3160(0x28004D30) WeChat/arm64 Weixin NetType/WIFI "
                "Language/zh_CN ABI/arm64 MiniProgramEnv/android"
            ),
        }
        if mini_route:
            h["mini-route"] = mini_route
        return h

    def request(self, method: str, path: str, json_body=None, params=None, mini_route: str = "", timeout: int = 20) -> dict:
        if not self.token:
            raise TokenExpiredError("QJL_TOKEN is empty")
        url = BASE_URL + path
        t0 = time.time()
        resp = self.session.request(
            method, url, json=json_body, params=params, headers=self._headers(mini_route), timeout=timeout
        )
        ms = int((time.time() - t0) * 1000)
        if resp.status_code != 200:
            log.warning("HTTP %s %s -> status=%s (%dms)", method, path, resp.status_code, ms)
        data = resp.json()
        code = data.get("code")
        if code == 403:
            raise TokenExpiredError(f"{path} -> 403 {data.get('msg')}")
        if code != 200:
            log.warning("API %s %s -> code=%s msg=%s (%dms)", method, path, code, data.get("msg"), ms)
        else:
            log.debug("API %s %s -> 200 (%dms)", method, path, ms)
        return data

    def check_health(self) -> dict:
        res = self.request(
            "POST",
            "/ghdata-biz/api/ghData/query",
            json_body={
                "module": "trade",
                "ghId": self.gh_id,
                "ghViewType": 10,
                "resultMode": "point",
                "dataNames": ["orderNum", "salesPrice"],
                "dateTag": "today",
            },
        )
        return res

    @staticmethod
    def _has_next(d: dict, page: int, page_size: int, got: int) -> bool:
        """判断是否还有下一页。

        平台各接口翻页字段不统一：
        - 订单列表返回 `pageInfo: {isNext, allPage, totalCounts}`，**没有** `hasNextPage`
          （isNext=2 表示有下一页，0 表示最后一页）；
        - 售后 / 主页 feed 返回顶层 `hasNextPage`；
        - 个别接口什么都不返回，只能靠"本页是否满页"猜。
        早期只判 `hasNextPage`，导致订单永远只拉第一页 100 单。这里统一兜住。
        """
        pi = d.get("pageInfo") or {}
        if pi:
            if "isNext" in pi:
                return bool(pi.get("isNext"))
            total_pages = pi.get("allPage")
            if total_pages:
                return page < int(total_pages)
        if "hasNextPage" in d:
            return bool(d.get("hasNextPage"))
        return got >= page_size

    def iter_orders(self, begin_utc: str, end_utc: str, page_size: int = 100, max_pages: int = 200):
        page = 1
        while page <= max_pages:
            res = self.request(
                "POST",
                f"/order-certificate/api/mina/homepage_certificate/query_order_certificate_list?page={page}&pageSize={page_size}",
                json_body={
                    "beginTime": begin_utc,
                    "endTime": end_utc,
                    "orderManagerType": 0,
                    "ghId": self.gh_id,
                    "keyword": "",
                    "tagType": 0,
                    "ghViewType": 10,
                    "logisticsModel": 0,
                },
            )
            if res.get("code") != 200:
                break
            d = res.get("data") or {}
            lst = d.get("entityList") or []
            if not lst:
                break
            yield page, lst
            if not self._has_next(d, page, page_size, len(lst)):
                break
            page += 1

    def iter_after_sales(self, page_size: int = 50, max_pages: int = 40):
        page = 1
        while page <= max_pages:
            res = self.request(
                "POST",
                "/after-sales-biz/as_order_search/v2/search",
                json_body={
                    "ghId": self.gh_id,
                    "ghViewType": 10,
                    "searchContent": "",
                    "sort": 110,
                    "asStatusList": [],
                    "asReturnGoodsStatusList": [],
                    "searchType": 10,
                    "orderSelectType": 0,
                    "page": page,
                    "pageSize": page_size,
                },
                mini_route="pro/pages/order-manage/order-after-sales-manage/order-after-sales-manage",
            )
            if res.get("code") != 200:
                break
            d = res.get("data") or {}
            lst = d.get("orderSearchInfoList") or []
            if not lst:
                break
            yield page, lst
            if not d.get("hasNextPage"):
                break
            page += 1

    def fetch_goods_rank_today(self, max_pages: int = 40) -> list[dict]:
        rows = []
        seen = set()
        for pg in range(1, max_pages + 1):
            res = self.request(
                "POST",
                "/ghdata-biz/api/ghData/queryPageGhGoodsRank",
                json_body={
                    "dataType": 10,
                    "pageSize": 30,
                    "ghViewType": 10,
                    "page": pg,
                    "ghId": self.gh_id,
                    "orderField": "uv",
                },
            )
            if res.get("code") != 200:
                break
            batch = (res.get("data") or {}).get("entityList") or []
            if not batch:
                break
            for g in batch:
                gid = g.get("goodsId")
                if gid and gid not in seen:
                    seen.add(gid)
                    rows.append(g)
            if len(batch) < 30:
                break
        return rows

    def fetch_feed_activities(self, max_pages: int = 20) -> list[dict]:
        rows = []
        seen = set()
        for pg in range(1, max_pages + 1):
            res = self.request(
                "POST",
                "/ghome-feed/ghome_feed/query_ghome_feed_v2",
                json_body={
                    "page": pg,
                    "pageSize": 50,
                    "ghId": self.gh_id,
                    "keyword": "",
                    "ghType": 105,
                    "visitorType": 20,
                },
            )
            if res.get("code") != 200:
                break
            d = res.get("data") or {}
            lst = d.get("feedItemDTOList") or []
            for it in lst:
                a = it.get("actItemDTO") or {}
                aid = a.get("actId")
                if aid and aid not in seen:
                    seen.add(aid)
                    rows.append(a)
            if not d.get("hasNextPage") or not lst:
                break
        return rows

    def fetch_activity_stats(self, act_id: int) -> dict:
        res = self.request(
            "POST",
            f"/act-data/stats/act_query_help_sale_parent_group_stats?actId={act_id}&ghId={self.gh_id}",
        )
        return (res.get("data") or {}) if res.get("code") == 200 else {}

    def fetch_child_activities(self, pact_id: int, max_pages: int = 5) -> list[dict]:
        rows = []
        for pg in range(1, max_pages + 1):
            res = self.request(
                "POST",
                "/activity-accessory/gh_activity/list_gh_child_activities",
                json_body={"ghId": self.gh_id, "pactId": str(pact_id), "page": pg, "pageSize": 50},
            )
            if res.get("code") != 200:
                break
            d = res.get("data")
            kids = d if isinstance(d, list) else ((d or {}).get("list") or (d or {}).get("records") or [])
            if not kids:
                break
            rows.extend(kids)
            if len(kids) < 50:
                break
        return rows

    def iter_selection_leaders(self, page_size: int = 50, max_pages: int = 200):
        for pg in range(1, max_pages + 1):
            res = self.request(
                "POST",
                "/ghome-relation/gh_selection_relation/query_list",
                json_body={
                    "parentGhId": self.gh_id,
                    "page": pg,
                    "pageSize": page_size,
                    "needDetail": True,
                    "sortType": 1,
                    "keyword": "",
                    "isAsc": False,
                    "allTimeFlag": 10,
                },
            )
            if res.get("code") != 200:
                break
            d = res.get("data") or {}
            lst = d.get("entityList") or []
            if not lst:
                break
            yield pg, lst
            if not d.get("hasNextPage") and len(lst) < page_size:
                break

    def fetch_leader_header(self, child_gh_id: str) -> dict:
        res = self.request(
            "POST",
            "/ghome-relation/help_sale/query_group_header_info",
            json_body={"childGhCode": child_gh_id, "parentGhCode": self.gh_id},
        )
        return (res.get("data") or {}) if res.get("code") == 200 else {}

    def fetch_leader_home(self, child_gh_id: str) -> dict:
        res = self.request(
            "GET",
            f"/user/gh_other_home/get_community_home_info?ghId={child_gh_id}",
        )
        return (res.get("data") or {}) if res.get("code") == 200 else {}
