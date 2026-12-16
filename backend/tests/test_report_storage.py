import unittest
from unittest.mock import MagicMock, patch

from app.services.report_storage import (
    DEFAULT_REPORT_BUCKET,
    build_report_storage_path,
    upload_report_pdf_to_supabase,
)


class ReportStorageTests(unittest.TestCase):
    def setUp(self):
        self.sample_report = {
            "title": "Due Diligence Report",
            "company": {
                "name": "DemoCo",
                "website": "https://demo.ventrix.example",
                "industry": "Workflow software",
            },
            "analysis_id": 7,
            "report_id": "rep-7",
            "generated_at": "2026-12-16T00:00:00Z",
            "overall_risk": "LOW",
            "final_assessment_category": "Promising",
            "sections": [],
            "disclaimer": "Demo disclaimer.",
        }

    def test_skips_upload_when_credentials_missing(self):
        with patch("app.services.report_storage.settings.SUPABASE_URL", ""), patch(
            "app.services.report_storage.settings.SUPABASE_SERVICE_ROLE_KEY", ""
        ):
            result = upload_report_pdf_to_supabase(self.sample_report, 7)
        self.assertIsNone(result)

    def test_uploads_pdf_when_credentials_configured(self):
        mock_bucket = MagicMock()
        mock_client = MagicMock()
        mock_client.storage.from_.return_value = mock_bucket

        with patch(
            "app.services.report_storage.settings.SUPABASE_URL",
            "https://example.supabase.co",
        ), patch(
            "app.services.report_storage.settings.SUPABASE_SERVICE_ROLE_KEY",
            "service-role-secret",
        ), patch(
            "app.services.report_storage.create_client",
            return_value=mock_client,
        ) as create_client_mock:
            result = upload_report_pdf_to_supabase(self.sample_report, 7)

        expected_path = build_report_storage_path(7)
        self.assertEqual(result, expected_path)
        create_client_mock.assert_called_once_with(
            "https://example.supabase.co", "service-role-secret"
        )
        mock_client.storage.from_.assert_called_once_with(DEFAULT_REPORT_BUCKET)
        mock_bucket.upload.assert_called_once()
        _, kwargs = mock_bucket.upload.call_args
        self.assertEqual(kwargs["path"], expected_path)
        self.assertTrue(kwargs["file"].startswith(b"%PDF"))
        self.assertEqual(kwargs["file_options"]["content-type"], "application/pdf")

    def test_swallows_storage_errors_and_returns_none(self):
        mock_bucket = MagicMock()
        mock_bucket.upload.side_effect = RuntimeError("network timeout")
        mock_client = MagicMock()
        mock_client.storage.from_.return_value = mock_bucket

        with patch(
            "app.services.report_storage.settings.SUPABASE_URL",
            "https://example.supabase.co",
        ), patch(
            "app.services.report_storage.settings.SUPABASE_SERVICE_ROLE_KEY",
            "service-role-secret",
        ), patch(
            "app.services.report_storage.create_client",
            return_value=mock_client,
        ):
            result = upload_report_pdf_to_supabase(self.sample_report, 7)

        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
