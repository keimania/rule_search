#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rule.krx.co.kr 직접 파서·연혁 추출·DB 동기화 단위 테스트."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from modules.krx_client import (
    CatalogRegulation,
    KRXAccessDeniedError,
    KRXRuleClient,
    classify_sort_category,
    normalize_krx_title,
    parse_krx_date,
)
from modules.krx_html_parser import parse_krx_regulation_html
from modules.krx_sync import (
    ensure_krx_metadata_tables,
    get_krx_sync_summary,
    save_parsed_revision,
    _select_target_revisions,
)


SAMPLE_KRX_HTML = """
<html><body>
<div class="historyWrap">
  <div onclick=" goRegulationView('330011206','N')">
    <div><b>유가증권시장 업무규정 시행세칙</b></div>
    <div>제177차 일부개정 2026. 09. 14. 세칙  제2499호</div>
  </div>
  <div onclick=" goRegulationView('330009461','N')">
    <div><b>유가증권시장 업무규정 시행세칙</b></div>
    <div>제176차 일부개정 2026. 09. 14. 세칙  제2496호</div>
  </div>
  <div onclick=" goRegulationView('210200859','N')">
    <div><b>유가증권시장 업무규정 시행세칙</b></div>
    <div>제175차  (타) 일부개정 2026. 04. 28. 세칙  제2433호</div>
  </div>
  <div onclick=" goRegulationView('330029717','N')">
    <div><b>유가증권시장 업무규정 시행세칙</b></div>
    <div>제178차 일부개정 9999. 12. 31. 세칙  제2522호</div>
  </div>
  <div onclick=" goRegulationView('204846001','N')">
    <div><b>유가증권시장업무규정시행세칙</b></div>
    <div>제정 2005. 01. 27. 세칙  제17호</div>
  </div>
</div>

<div id="regulCont" class="lawbon">
  <p class="title">유가증권시장 업무규정 시행세칙</p>
  <p class="jang">[일부개정 2026. 9. 11 세칙 제2499호 &lt;시행일 : 2026. 9. 14&gt;]</p>
  <div id="innerbody" class="innerbody">
    <p class="jang"><a name="100">제1장 총칙</a></p>
    <p class="jeol"><a name="101">제1절 통칙</a></p>

    <div id="201">
      <img class="histIcon" alt="조항 인쇄" onclick="printJo('330011206','201','bon1');"/>
      <div class="Mjo" id="jo">
        <a name="bon1"><strong>제1조(목적)</strong></a>이 세칙은 「<a class="lawlk" href="javascript:onclick=link('330007789','bon1');">유가증권시장 업무규정</a>」의 시행에 관하여 필요한 사항을 정함을 목적으로 한다.
      </div>
      <div class="jotag">[전문개정 2009. 2. 3.]</div>
    </div>

    <div id="202">
      <div class="Mjo" id="jo">
        <a name="bon2_2"><strong>제2조의2(정의 및 기준(특례)&lt;개정 2024. 5. 1.&gt;)</strong></a>① 이 세칙에서 정하는 기준은 다음 각 호와 같다. <span class="jotag2">&lt;개정 2025. 1. 1.&gt;</span><br/>
        <div id="ho">1. 기본 요건: 「<a class="lawlk" href="javascript:link_law('283193','023400','20260101');">자본시장법 제234조</a>」에 따른 요건</div>
        <div id="mok">가. 상장기간 1년 이상</div>
        <div id="mok">나. 보유비율 95% 이상</div>
        <div id="ho">2의2. 가지호 요건: 아래 표 참조
          <div>
            <table>
              <tr><th rowspan="2">구분</th><th colspan="2">기준금액</th></tr>
              <tr><th>2027년</th><th>2028년</th></tr>
              <tr><td>매출액</td><td>100억원</td><td>200억원</td></tr>
            </table>
          </div>
        </div>
        <div id="hang">② 제1항에도 불구하고 예외를 적용할 수 있다.</div>
      </div>
    </div>

    <div id="205">
      <div class="Mjo" id="jo">
        <a name="bon5"><strong>제5조</strong></a>삭제 <span class="jotag2">&lt;2019. 7. 11.&gt;</span><br/>
      </div>
    </div>

    <p class="buchik_title"><a name="901">부칙 &lt;제17호, 2005. 1. 24.&gt;</a></p>
    <div id="jo"><a name="buc1"><strong>제1조(시행일)</strong></a> 이 세칙은 2005년 1월 27일부터 시행한다.</div>
    <div id="jo">① (적용례) 종전 규정에 따른다. ② (경과조치) 기존 거래는 유효하다.</div>

    <p class="buchik_title"><a name="902">부칙 &lt;제2499호, 2026. 9. 11.&gt;</a></p>
    <div id="jo">이 세칙은 2026년 9월 14일부터 시행한다.</div>
  </div>
</div>

<div id="byullist">
  <p class="attachText">
    <span onclick="downFileView('유가증권시장 업무규정 시행세칙_별표1.hwp','210032775.hwp','ATTACH');">[별표 1] 호가가격단위표</span>
  </p>
</div>
</body></html>
"""


class TestKRXDirectParser(unittest.TestCase):
    def test_parse_krx_date_and_sentinels(self):
        self.assertEqual(parse_krx_date("2026. 09. 14."), ("20260914", False))
        self.assertEqual(parse_krx_date("2026.9.1"), ("20260901", False))
        self.assertEqual(parse_krx_date("6666. 12. 31."), ("", True))
        self.assertEqual(parse_krx_date("7777. 12. 31."), ("", True))
        self.assertEqual(parse_krx_date("9999. 12. 31."), ("", True))
        self.assertEqual(parse_krx_date("시행예정"), ("", True))
        self.assertEqual(normalize_krx_title("유가증권시장 업무규정_전문 "), "유가증권시장 업무규정")
        self.assertEqual(classify_sort_category(">7>2"), "유가증권시장")
        self.assertEqual(classify_sort_category(">7>11"), "시장감시·분쟁조정")

    def test_extract_revision_history_dedup_same_day_and_sentinels(self):
        revs = KRXRuleClient.extract_revision_history(
            SAMPLE_KRX_HTML,
            canonical_name="유가증권시장 업무규정 시행세칙",
            obookid="111",
            today_str="20261216",
        )
        self.assertEqual(len(revs), 5)
        by_bid = {r.bookid: r for r in revs}

        # 동일 시행일(20260914) 177차만 canonical, 176차는 비대표본
        self.assertTrue(by_bid["330011206"].is_canonical_for_date)
        self.assertFalse(by_bid["330009461"].is_canonical_for_date)
        self.assertEqual(by_bid["330011206"].revcha, 177)

        # (타) 일부개정 파싱
        self.assertEqual(by_bid["210200859"].rev_type, "(타) 일부개정")
        self.assertEqual(by_bid["210200859"].effective_date, "20260428")

        # 9999.12.31 센티널은 시행예정으로 마킹되고 effective_date=""
        self.assertTrue(by_bid["330029717"].is_scheduled)
        self.assertEqual(by_bid["330029717"].effective_date, "")

        # 2005 제정본도 최신 대표 규정명으로 통합되어 이력 연속성 유지
        self.assertEqual(by_bid["204846001"].regulation_name, "유가증권시장 업무규정 시행세칙")
        self.assertEqual(by_bid["204846001"].raw_title, "유가증권시장업무규정시행세칙")
        self.assertEqual(by_bid["204846001"].effective_date, "20050127")

        # 대상 선택: 기본(all) -> 유효·대표본 3건 (20260914, 20260428, 20050127)
        selected_all = _select_target_revisions(revs, history_mode="all")
        self.assertEqual([r.bookid for r in selected_all], ["330011206", "210200859", "204846001"])
        selected_latest = _select_target_revisions(revs, history_mode="latest")
        self.assertEqual([r.bookid for r in selected_latest], ["330011206"])

    def test_parse_krx_regulation_html_clauses_tables_links_addenda(self):
        parsed = parse_krx_regulation_html(SAMPLE_KRX_HTML)
        df = parsed.clauses_df

        self.assertEqual(parsed.header_meta["promul_date"], "20260911")
        self.assertEqual(parsed.header_meta["effective_date"], "20260914")
        self.assertEqual(parsed.header_meta["promul_no"], "세칙 제2499호")

        bon = df[df["장번호"] != "부칙"].reset_index(drop=True)
        buc = df[df["장번호"] == "부칙"].reset_index(drop=True)

        # 본칙 조항 구조 검증
        bon_refs = bon["참조번호"].tolist()
        self.assertEqual(
            bon_refs,
            [
                "제1조",
                "제2조의2제①항",
                "제2조의2제①항제1호",
                "제2조의2제①항제1호가목",
                "제2조의2제①항제1호나목",
                "제2조의2제①항제2호의2",
                "제2조의2제②항",
                "제5조",
            ],
        )

        # jotag 병합 검증
        self.assertIn("[전문개정 2009. 2. 3.]", bon.loc[0, "내용"])
        # 중첩 괄호 조명 보존 검증
        self.assertEqual(bon.loc[1, "조명"], "정의 및 기준(특례)<개정 2024. 5. 1.>")
        # 호 번호 접두 제거, 목 기호 보존 검증
        self.assertTrue(bon.loc[2, "내용"].startswith("기본 요건:"))
        self.assertTrue(bon.loc[3, "내용"].startswith("가. 상장기간"))
        # 삭제 조문 규격 검증
        del_row = bon[bon["참조번호"] == "제5조"].iloc[0]
        self.assertEqual(del_row["조명"], "삭제")
        self.assertEqual(del_row["내용"], "제5조 삭제 <2019. 7. 11.>")

        # HTML 표 rowspan/colspan 파싱 및 검색용 인라인 요약 검증
        self.assertEqual(len(parsed.tables), 1)
        tbl = parsed.tables[0]
        self.assertEqual(tbl.ref_no, "제2조의2제①항제2호의2")
        self.assertIn("100억원", tbl.markdown)
        self.assertIn("200억원", tbl.markdown)
        self.assertIn("100억원", bon.loc[5, "내용"])  # 본문 검색에도 노출

        # 공식 법령 링크 추출 검증
        self.assertEqual(len(parsed.official_links), 2)
        link_types = {lk.link_type for lk in parsed.official_links}
        self.assertEqual(link_types, {"krx_rule", "external_law"})

        # 부칙 분리(제1조 명시, 인라인 ①/②, 단일문장 부칙) 검증
        self.assertGreaterEqual(len(buc), 4)
        self.assertEqual(buc.iloc[0]["참조번호"], "제1조")
        self.assertEqual(buc.iloc[1]["참조번호"], "제1조제①항")
        self.assertEqual(buc.iloc[2]["참조번호"], "제1조제②항")
        self.assertEqual(buc.iloc[-1]["내용"], "이 세칙은 2026년 9월 14일부터 시행한다.")

        # 별표 첨부파일 추출 검증
        self.assertEqual(len(parsed.annexes), 1)
        self.assertEqual(parsed.annexes[0].serverfile, "210032775.hwp")

    def test_save_parsed_revision_sqlite_idempotency_and_cutoff_compat(self):
        parsed = parse_krx_regulation_html(SAMPLE_KRX_HTML)
        revs = KRXRuleClient.extract_revision_history(
            SAMPLE_KRX_HTML,
            canonical_name="유가증권시장 업무규정 시행세칙",
            obookid="111",
            today_str="20261216",
        )
        top_rev = [r for r in revs if r.bookid == "330011206"][0]

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            ensure_krx_metadata_tables(conn, is_pg=False)

            st1, n1 = save_parsed_revision(conn, False, top_rev, parsed, write_clauses=True, overwrite_clauses=False)
            self.assertEqual(st1, "inserted")
            self.assertEqual(n1, len(parsed.clauses_df))

            # 재실행 시 기존 데이터 보존(skipped)
            st2, n2 = save_parsed_revision(conn, False, top_rev, parsed, write_clauses=True, overwrite_clauses=False)
            self.assertEqual(st2, "skipped")
            self.assertEqual(n2, 0)

            # 업그레이드(overwrite=True) 시 깔끔하게 교체
            st3, n3 = save_parsed_revision(conn, False, top_rev, parsed, write_clauses=True, overwrite_clauses=True)
            self.assertEqual(st3, "updated")
            self.assertEqual(n3, len(parsed.clauses_df))

            # 메타데이터 통계 확인
            stats = get_krx_sync_summary(conn)
            self.assertEqual(stats["synced_revisions"], 1)
            self.assertEqual(stats["tables_count"], 1)
            self.assertEqual(stats["links_count"], 2)

            # app.py get_addendum_cutoffs() 호환성 검증: 본칙 행 id < 부칙 최초 행 id
            cur = conn.cursor()
            cur.execute("SELECT id, unique_key, ref_no FROM regulation_history ORDER BY id")
            all_rows = cur.fetchall()
            bon_ids = [r[0] for r in all_rows if not r[1].startswith("부칙_")]
            buc_ids = [r[0] for r in all_rows if r[1].startswith("부칙_")]
            self.assertTrue(bon_ids and buc_ids)
            self.assertLess(max(bon_ids), min(buc_ids))
            conn.close()

    def test_filter_catalog_exact_match_priority(self):
        cat = [
            CatalogRegulation(
                obookid="109", latest_bookid="330007789", regulation_name="유가증권시장 업무규정",
                raw_title="유가증권시장 업무규정", bookcd="규정", dept_name="", sort_key=">7>2",
                category_group="유가증권시장", latest_revcha=61, latest_effective_date="20260914",
                raw_startdt="2026.9.14.", latest_promul_date="20260909", promul_no="2497",
            ),
            CatalogRegulation(
                obookid="111", latest_bookid="330011206", regulation_name="유가증권시장 업무규정 시행세칙",
                raw_title="유가증권시장 업무규정 시행세칙", bookcd="세칙", dept_name="", sort_key=">7>2",
                category_group="유가증권시장", latest_revcha=177, latest_effective_date="20260914",
                raw_startdt="2026.9.14.", latest_promul_date="20260911", promul_no="2499",
            ),
        ]
        # 정확 일치 시 시행세칙 오매칭 방지
        exact = KRXRuleClient.filter_catalog(cat, reg_names=["유가증권시장 업무규정"])
        self.assertEqual([c.regulation_name for c in exact], ["유가증권시장 업무규정"])

        # 부분 키워드만 전달 시 매칭되는 전체 반환
        partial = KRXRuleClient.filter_catalog(cat, reg_names=["업무규정"])
        self.assertEqual(len(partial), 2)

    def test_init_session_403_akamai_raises_immediately_without_retry(self):
        class _FakeResponse:
            status_code = 403
            url = "https://rule.krx.co.kr/out/index.do"
            text = (
                "<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD><BODY>"
                "Reference&#32;&#35;18&#46;9d51c317&#46;1797494743&#46;16b730f6"
                "<P>https&#58;&#47;&#47;errors&#46;edgesuite&#46;net&#47;18&#46;9d51c317</P>"
                "</BODY></HTML>"
            )

            def raise_for_status(self):
                raise AssertionError("raise_for_status should not be reached on 403")

        class _FakeSession:
            def __init__(self):
                self.headers = {}
                self.get_calls = 0

            def get(self, url, timeout=None):
                self.get_calls += 1
                return _FakeResponse()

            def post(self, *args, **kwargs):
                raise AssertionError("post should not be reached when init_session is blocked")

        fake_session = _FakeSession()
        client = KRXRuleClient(delay_sec=0.0, max_retries=3, session=fake_session)
        with self.assertRaises(KRXAccessDeniedError) as ctx:
            client.fetch_catalog(public_only=True)

        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertEqual(fake_session.get_calls, 1)
        msg = str(ctx.exception)
        self.assertIn("Akamai Access Denied", msg)
        self.assertIn("Reference #18.9d51c317.1797494743.16b730f6", msg)
        self.assertIn("./sync.sh", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
