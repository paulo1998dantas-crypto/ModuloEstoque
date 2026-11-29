import sys
import unittest
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from openpyxl import load_workbook
import test_purchase_requests as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "estoque_app"))
from services import purchase_requests as pr
from purchase_request_export import build_workbook, COLUMNS, XLSX_MIME


def values(sheet):
    return [dict(zip([cell.value for cell in sheet[4]], row))
            for row in sheet.iter_rows(min_row=5, values_only=True)]


class PurchaseRequestExportTests(unittest.TestCase):
    setUpBase = fixtures.PurchaseRequestTests.setUpBase
    setUp = fixtures.PurchaseRequestTests.setUp
    tearDown = fixtures.PurchaseRequestTests.tearDown
    request = fixtures.PurchaseRequestTests.request
    order = fixtures.PurchaseRequestTests.order
    work_order = fixtures.PurchaseRequestTests.work_order

    def export(self, filters=None):
        return load_workbook(build_workbook(pr.export_data(self.db, filters or {}, self.operator),
                                           filters or {}, "OPERADOR"))

    def test_export_includes_all_pages_and_retains_one_row_per_request(self):
        first = self.work_order(3185)
        second = self.work_order(3186)
        original = self.request(work_order_ids=[first, second], sector="PRODUÇÃO")
        base = pr.get(self.db, original["id"])
        copies = [dict(base, id=str(uuid4()), idempotency_key=str(uuid4()), status="CANCELADA")
                  for _ in range(101)]
        self.db.execute(pr.requests.insert(), copies)
        self.db.commit()
        self.assertEqual(100, len(pr.listing(self.db, {})["items"]))
        exported = values(self.export()["Solicitações"])
        self.assertEqual(1, len(exported))
        self.assertEqual(1, len({row["ID da solicitação"] for row in exported}))
        historical = values(self.export()["Histórico"])
        self.assertEqual(102, len({row["ID da solicitação"] for row in historical}))
        linked = next(row for row in exported if row["ID da solicitação"] == original["id"])
        self.assertIn("TA003185", linked["Referência / O.S. / setor"])
        self.assertIn("TA003186", linked["Referência / O.S. / setor"])

    def test_export_filters_origin_status_dates_and_linked_work_order(self):
        other = self.request(sector="GERAL")
        order = self.work_order(3191)
        row = self.request(origin="PCP", user=self.pcp, sector="PRODUÇÃO", work_order_ids=[order])
        filters = {"q": "3191", "origin": "PCP", "status": "SOLICITADA",
                   "from": "2026-10-15", "to": "2026-10-15", "page": "999"}
        book = self.export(filters)
        exported = values(book["Solicitações"])
        self.assertEqual([row["id"]], [r["ID da solicitação"] for r in exported])
        history = values(book["Histórico"])
        self.assertTrue(history)
        self.assertEqual({row["id"], other["id"]}, {r["ID da solicitação"] for r in history})
        self.assertIn("Origem: PCP", book["Solicitações"]["A2"].value)

    def test_empty_export_has_headers_and_valid_sheets(self):
        book = self.export({"q": "inexistente"})
        self.assertEqual(["Solicitações", "Histórico"], book.sheetnames)
        self.assertEqual([], values(book["Solicitações"]))
        self.assertEqual(len(COLUMNS), book["Solicitações"].max_column)
        self.assertEqual("D5", book["Solicitações"].freeze_panes)
        self.assertEqual("A4:AT4", book["Solicitações"].auto_filter.ref)

    def test_quantities_and_dates_are_typed_and_time_is_brasilia(self):
        row = self.request(quantity="2.375")
        stamp = datetime(2026, 10, 8, 2, 30, tzinfo=timezone.utc)
        self.db.execute(pr.requests.update().where(pr.requests.c.id == row["id"])
                        .values(created_at=stamp, updated_at=stamp))
        self.db.commit()
        book = self.export()
        exported = values(book["Solicitações"])[0]
        self.assertEqual(2.375, exported["Quantidade"])
        self.assertEqual(datetime(2026, 10, 7, 23, 30), exported["Solicitada em (Brasília)"])
        self.assertEqual(datetime(2026, 10, 15), exported["Necessidade"])
        self.assertEqual("s", book["Solicitações"]["D5"].data_type)

    def test_user_text_cannot_be_executed_as_formula(self):
        self.request(notes='=HYPERLINK("https://example.invalid","teste")')
        book = self.export()
        cell = book["Solicitações"]["Y5"]
        self.assertEqual("s", cell.data_type)
        self.assertTrue(cell.value.startswith("="))
        self.assertFalse(any(cell.data_type == "f" for sheet in book for row in sheet for cell in row))

    def test_assumed_date_is_a_real_brasilia_timestamp_in_excel(self):
        row = self.request()
        pr.transition(self.db, row["id"], {"action": "ASSUMIR", "version": row["version"],
            "reason": "Iniciar compra"}, self.buyer)
        stamp = datetime(2026, 10, 8, 2, 30, tzinfo=timezone.utc)
        self.db.execute(pr.events.update().where(pr.events.c.request_id == row["id"],
            pr.events.c.action == "ASSUMIR").values(created_at=stamp))
        self.db.commit()
        exported = values(self.export()["Solicitações"])[0]
        self.assertEqual(datetime(2026, 10, 7, 23, 30), exported["Assumida em (Brasília)"])
        self.assertEqual("COMPRADOR", exported["Assumida por"])
        self.assertIsNone(exported["Conclusão compras (Brasília)"])

    def test_history_keeps_before_after_actor_and_reason(self):
        row = self.request()
        pr.transition(self.db, row["id"], {"action": "EDITAR", "version": row["version"],
            "sku_codigo": "MAT-001", "quantity": "3", "needed_at": row["needed_at"],
            "sector": "GERAL", "work_order_ids": [], "reason": "Corrigir quantidade"}, self.operator)
        self.db.commit()
        history = values(self.export()["Histórico"])
        changed = next(item for item in history if item["Ação"] == "EDITAR" and item["Campo"] == "quantity")
        self.assertEqual("OPERADOR", changed["Usuário"])
        self.assertEqual("Corrigir quantidade", changed["Motivo"])
        self.assertEqual("2.000", changed["Antes"])
        self.assertEqual("3", changed["Depois"])

    def test_long_audit_values_are_not_silently_truncated(self):
        row = self.request()
        data = pr.export_data(self.db, {})
        text = "á" * 70000
        data["events"] = [{"id": "evento", "request_id": row["id"], "action": "EDIÇÃO",
            "before_data": {}, "after_data": {"text": text}, "reason": "", "actor": "PCP"}]
        book = load_workbook(build_workbook(data))
        exported = values(book["Histórico"])
        self.assertEqual(text, "".join(item["Depois"] for item in exported))
        self.assertEqual([1, 2, 3], [item["Parte"] for item in exported])

    def test_historical_reference_review_and_normalization_are_exported(self):
        row = self.request()
        pr.reference_backfill.create(self.engine, checkfirst=True)
        self.db.execute(pr.requests.update().where(pr.requests.c.id == row["id"])
                        .values(reference="OS 9999"))
        self.db.execute(pr.reference_backfill.insert().values(
            request_id=row["id"], original_reference="OS 9999", result="SEM_MATCH",
            linked_work_orders=0, unresolved_tokens="{9999}"))
        self.db.commit()
        book = self.export()
        exported = values(book["Solicitações"])[0]
        self.assertEqual("SEM_MATCH", exported["Revisão do vínculo histórico"])
        self.assertEqual("9999", exported["Referências históricas sem vínculo"])
        self.assertTrue(any(item["Ação"] == "NORMALIZACAO_REFERENCIAS"
                            for item in values(book["Histórico"])))

    def test_closed_request_displays_completed_without_changing_audit(self):
        row = self.request()
        self.order([row["id"]])
        self.db.commit()
        book = self.export()
        self.assertEqual([], values(book["Solicitações"]))
        history = values(book["Histórico"])
        self.assertTrue(any(r["Depois"] == "CONCLUIDA" for r in history if r["Campo"] == "status"))

    def test_pending_and_full_history_are_separate_even_with_closed_status_filter(self):
        completed = self.request(sector="GERAL")
        self.order([completed["id"]])
        cancelled = self.request(sector="ADMINISTRATIVO")
        pr.transition(self.db, cancelled["id"], {"action":"EXCLUIR", "version":1,
            "reason":"Excluída conforme revisão"}, self.buyer)
        pending = self.request(sector="PRODUÇÃO")
        pr.transition(self.db, pending["id"], {"action":"ASSUMIR", "version":1,
            "reason":"Em tratamento"}, self.buyer)
        self.db.commit()
        book = self.export({"status":"CONCLUIDA", "q":"sem resultado"})
        self.assertEqual([], values(book["Solicitações"]))
        self.assertEqual({completed["id"],cancelled["id"],pending["id"]},
                         {r["ID da solicitação"] for r in values(book["Histórico"])})
        self.assertEqual([pending["id"]],
                         [r["ID da solicitação"] for r in values(self.export()["Solicitações"])])


class PurchaseRequestExportRouteTests(unittest.TestCase):
    setUpBase = fixtures.PurchaseRequestRouteTests.setUpBase
    setUp = fixtures.PurchaseRequestRouteTests.setUp
    tearDown = fixtures.PurchaseRequestRouteTests.tearDown
    request = fixtures.PurchaseRequestRouteTests.request

    def test_local_and_internal_exports_return_excel_attachment(self):
        self.request()
        for prefix in ("/api/erp/", "/api/erp/internal/"):
            with self.subTest(prefix=prefix):
                response = self.client.get(prefix + "purchase-requests/export.xlsx?q=MAT")
                self.assertEqual(200, response.status_code)
                self.assertEqual(XLSX_MIME, response.mimetype)
                self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertEqual("no-store", response.headers["Cache-Control"])
                self.assertEqual(1, len(values(load_workbook(BytesIO(response.data))["Solicitações"])))
                response.close()

    def test_superseded_dates_are_hidden_in_history_api_and_excel_but_remain_in_audit(self):
        original_time = datetime(2024, 1, 10, 14, 30, tzinfo=timezone.utc)
        with patch.object(pr, "now", return_value=original_time):
            row = self.request(needed_at="2024-02-15")
        for action, changes in (
            ("ALTERAR_DATA_SOLICITACAO", {"requested_on": "2024-01-11"}),
            ("ALTERAR_DATA_NECESSIDADE", {"needed_at": "2024-03-18"}),
            ("EDITAR", {"sku_codigo": "MAT-001", "quantity": "3",
                        "needed_at": "2024-04-20", "reason": "Antiga: 2024-03-18"}),
        ):
            row = pr.transition(self.db, row["id"], {"action": action, "version": row["version"],
                                **changes}, self.buyer)["request"]
        self.db.commit()

        audit = pr.history(self.db, row["id"])["events"]
        self.assertEqual("2024-02-15", audit[0]["after_data"]["needed_at"])
        self.assertEqual(original_time.isoformat(), audit[0]["created_at"])
        self.assertIn("ALTERAR_DATA_SOLICITACAO", {event["action"] for event in audit})

        for prefix in ("/api/erp/", "/api/erp/internal/"):
            with self.subTest(prefix=prefix):
                response = self.client.get(prefix + "purchase-requests/" + row["id"] + "/history")
                self.assertEqual(200, response.status_code)
                self.assertEqual("no-store", response.headers["Cache-Control"])
                self.assertEqual(row["created_at"], response.json["request"]["created_at"])
                self.assertEqual(row["needed_at"], response.json["request"]["needed_at"])
                visible = response.json["events"]
                self.assertEqual(["SOLICITADA", "EDITAR"], [event["action"] for event in visible])
                self.assertIsNone(visible[0]["created_at"])
                self.assertEqual("", visible[1]["reason"])
                self.assertEqual("3", visible[1]["after_data"]["quantity"])
                for event in visible:
                    for snapshot in (event["before_data"], event["after_data"]):
                        self.assertTrue({"created_at", "needed_at", "updated_at"}.isdisjoint(snapshot))
                response = self.client.get(prefix + "purchase-requests/export.xlsx")
                self.assertEqual(200, response.status_code)
                with BytesIO(response.data) as workbook_data:
                    book = load_workbook(workbook_data)
                    self.addCleanup(book.close)
                    current = values(book["Solicitações"])[0]
                    self.assertEqual(datetime(2024, 1, 11, 11, 30), current["Solicitada em (Brasília)"])
                    self.assertEqual(datetime(2024, 4, 20), current["Necessidade"])
                    history = values(book["Histórico"])
                    self.assertEqual({"SOLICITADA", "EDITAR"}, {event["Ação"] for event in history})
                    self.assertTrue({"created_at", "needed_at", "updated_at"}.isdisjoint(
                        event["Campo"] for event in history))
                    self.assertTrue(all(event["Data / hora (Brasília)"] is None for event in history
                                        if event["Ação"] == "SOLICITADA"))
                response.close()

    def test_inactive_user_cannot_export(self):
        self.actor.active = False
        response = self.client.get("/api/erp/purchase-requests/export.xlsx")
        self.assertEqual(403, response.status_code)
        self.assertEqual("application/json", response.mimetype)

    def test_invalid_date_does_not_download_a_broken_workbook(self):
        response = self.client.get("/api/erp/purchase-requests/export.xlsx?from=ontem")
        self.assertEqual(400, response.status_code)
        self.assertIn("Filtro de data", response.json["error"])


if __name__ == "__main__":
    unittest.main()
