# tests/test_wf_document_ingest.py
# 2026-11-17: ponowna wysyłka dokumentów huba do Paperless-ngx
# (wf/services/document_ingest.py) i rozdział od wysyłki e-Doręczeń.
from __future__ import annotations

import os
import unittest
import uuid

from tests.test_wf_instance_documents import REPO, _Base
from wf.models import DocumentVersion
from wf.services import document_ingest


class FlakyUploads:
    """Paperless, który odrzuca wysyłkę, dopóki `down` jest ustawione."""

    def __init__(self, paperless):
        self.paperless = paperless
        self.down = True

    def __getattr__(self, name):
        return getattr(self.paperless, name)

    def upload_document(self, content, filename, **kwargs):
        if self.down:
            raise ConnectionError('Paperless niedostępny')
        return self.paperless.upload_document(content, filename, **kwargs)

    def get_or_create_document_type(self, name):
        return 2


class ConsumingPaperless:
    """2026-11-27: Paperless z wynikiem konsumpcji (`task`) i archiwum
    (`archive`: id -> treść) - duplikaty i błędy konsumpcji."""

    def __init__(self, paperless, task: dict):
        self.paperless = paperless
        self.task = task
        self.archive: dict[int, bytes] = {}
        self.checksum_lookups = 0

    def __getattr__(self, name):
        return getattr(self.paperless, name)

    def get_task(self, task_id):
        return dict(self.task)

    @staticmethod
    def is_duplicate_task(task):
        from connector.paperless.connector import PaperlessConnector
        return PaperlessConnector.is_duplicate_task(task)

    @staticmethod
    def duplicate_document_id(task):
        from connector.paperless.connector import PaperlessConnector
        return PaperlessConnector.duplicate_document_id(task)

    @staticmethod
    def task_document_id(task):
        from connector.paperless.connector import PaperlessConnector
        return PaperlessConnector.task_document_id(task)

    def find_document_by_checksum(self, content):
        self.checksum_lookups += 1
        return next((doc_id for doc_id, data in self.archive.items() if data == content), None)

    def download_document(self, document_id, original=False):
        return self.archive[document_id]

    def discard_staged(self, path):
        os.remove(path)


class DocumentIngestTest(_Base):

    def setUp(self) -> None:
        super().setUp()
        self.flaky = FlakyUploads(self.paperless)
        self.publish('dokumenty', 'Process_Dokumenty', REPO)
        self.instance = self.start('dokumenty')

    def version(self, document_id: str) -> DocumentVersion:
        self.db.expire_all()
        return self.db.query(DocumentVersion).filter_by(document_id=uuid.UUID(document_id)).one()

    def upload_while_down(self) -> str:
        from unittest import mock
        with mock.patch('connector.paperless.get_connector', return_value=self.flaky):
            response = self.upload(self.instance['id'], role='main')
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['id']

    def test_failed_upload_is_retried(self):
        document_id = self.upload_while_down()
        version = self.version(document_id)
        self.assertEqual(version.ingest_status.value, 'staged')
        self.assertIn('niedostępny', version.ingest_error)

        result = document_ingest.submit_pending(self.db, self.flaky)  # nadal niedostępny
        self.assertEqual((result.submitted, result.retried_later), (0, 1))
        self.assertEqual(self.version(document_id).ingest_status.value, 'staged')

        self.flaky.down = False
        result = document_ingest.submit_pending(self.db, self.flaky)
        self.assertEqual(result.submitted, 1)
        version = self.version(document_id)
        self.assertEqual(version.ingest_status.value, 'submitted')
        self.assertIsNone(version.ingest_error)
        self.assertEqual(self.paperless.uploads, ['zarzadzenie.pdf'])

    def test_tampered_staging_file_is_not_archived(self):
        document_id = self.upload_while_down()
        with open(self.version(document_id).staging_path, 'wb') as handle:
            handle.write(b'%PDF-1.7\npodmieniony\n%%EOF')
        self.flaky.down = False
        result = document_ingest.submit_pending(self.db, self.flaky)
        self.assertEqual((result.submitted, result.rejected), (0, 1))
        version = self.version(document_id)
        self.assertEqual(version.ingest_status.value, 'failed')
        self.assertIn('inny skrót', version.ingest_error)
        self.assertEqual(self.paperless.uploads, [])
        # odrzucona wersja nie wraca do kolejki
        self.assertEqual(document_ingest.pending_versions(self.db, 50), [])

    def test_edr_job_leaves_hub_documents_alone(self):
        from connector.edoreczenia.edr_paperless import submit_staged_documents
        document_id = self.upload_while_down()
        self.flaky.down = False
        self.assertEqual(submit_staged_documents(self.db, self.flaky), 0)
        self.assertEqual(self.version(document_id).ingest_status.value, 'staged')

    # --- 2026-11-27: wynik konsumpcji nie może zostawić wersji bez treści ---

    def submitted(self) -> str:
        response = self.upload(self.instance['id'], role='main')
        self.assertEqual(response.status_code, 201, response.text)
        document_id = response.json()['id']
        self.assertEqual(self.version(document_id).ingest_status.value, 'submitted')
        return document_id

    def poll(self, paperless) -> None:
        from wf.services.process_service import get_service
        get_service()  # bez cyklu importów
        document_ingest.poll_submitted(self.db, paperless, actor=self.current_user)

    def test_success_with_lowercase_status_links_document(self):
        """2026-12-01: Paperless zwraca `status: success` małymi literami.

        Wcześniejsze porównanie z `SUCCESS` oznaczało udane zadanie jako
        failed i dokument nie miał treści do pobrania.
        """
        document_id = self.submitted()
        self.poll(ConsumingPaperless(self.paperless, {
            'status': 'success', 'related_document': 42}))
        version = self.version(document_id)
        self.assertEqual((version.ingest_status.value, version.paperless_version_id),
                         ('done', 42))
        self.assertEqual(version.document.paperless_document_id, 42)

    def test_duplicate_points_to_existing_document(self):
        from wf.services import instance_documents
        from tests.test_wf_instance_documents import PDF
        document_id = self.submitted()
        paperless = ConsumingPaperless(self.paperless, {
            'status': 'FAILURE', 'result': 'Not consuming zarzadzenie.pdf: It is a duplicate of '
                                           'Akt założycielski (#77).'})
        paperless.archive[77] = PDF
        self.poll(paperless)
        version = self.version(document_id)
        self.assertEqual((version.ingest_status.value, version.paperless_version_id), ('duplicate', 77))
        self.assertFalse(os.path.exists(version.staging_path))  # treść jest w archiwum
        with unittest.mock.patch('connector.paperless.get_connector', return_value=paperless):
            content = instance_documents.version_content(self.db, version.document)
        self.assertEqual(content.content, PDF)

    def test_duplicate_without_id_is_found_by_checksum(self):
        from tests.test_wf_instance_documents import PDF
        document_id = self.submitted()
        paperless = ConsumingPaperless(self.paperless, {
            'status': 'FAILURE', 'result': 'Not consuming zarzadzenie.pdf: It is a duplicate.'})
        paperless.archive[12] = PDF
        self.poll(paperless)
        self.assertEqual(self.version(document_id).paperless_version_id, 12)
        self.assertEqual(paperless.checksum_lookups, 1)

    def test_unresolved_duplicate_and_failure_keep_local_file(self):
        for result in ('Not consuming zarzadzenie.pdf: It is a duplicate.', 'Błąd OCR'):
            with self.subTest(result=result):
                document_id = self.submitted()
                self.poll(ConsumingPaperless(self.paperless, {'status': 'FAILURE', 'result': result}))
                version = self.version(document_id)
                self.assertIn(version.ingest_status.value, ('duplicate', 'failed'))
                self.assertIsNone(version.paperless_version_id)
                self.assertTrue(os.path.exists(version.staging_path))

    def test_lost_duplicate_is_relinked_after_hash_check(self):
        from tests.test_wf_instance_documents import PDF, PDF2
        for archived, linked in ((PDF2, None), (PDF, 77)):
            with self.subTest(linked=linked):
                document_id = self.submitted()
                version = self.version(document_id)
                # stan sprzed poprawki: duplikat z usuniętym plikiem lokalnym
                os.remove(version.staging_path)
                version.ingest_status = document_ingest.IngestStatus.DUPLICATE
                version.ingest_error = 'Not consuming: It is a duplicate of Akt (#77).'
                self.db.commit()
                paperless = ConsumingPaperless(self.paperless, {})
                paperless.archive[77] = archived
                document_ingest.relink_duplicates(self.db, paperless)
                version = self.version(document_id)
                self.assertEqual(version.paperless_version_id, linked)
                version.ingest_status = document_ingest.IngestStatus.DONE  # poza kolejnym obrotem
                self.db.commit()


if __name__ == '__main__':
    unittest.main()
