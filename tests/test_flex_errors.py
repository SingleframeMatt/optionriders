import unittest
from unittest.mock import patch
import trade_journal as journal


class FlexErrorsTests(unittest.TestCase):
    def test_expired_token_is_safe_and_specific(self):
        body = '<FlexStatementResponse><Status>Fail</Status><ErrorCode>1012</ErrorCode><ErrorMessage>secret-token</ErrorMessage></FlexStatementResponse>'
        with patch.object(journal, '_http_get', return_value=body):
            with self.assertRaises(journal.FlexError) as error:
                journal.fetch_flex_report('secret-token', '123')
        self.assertEqual(error.exception.code, '1012')
        self.assertNotIn('secret-token', str(error.exception))

    def test_xml_declaration_does_not_hide_pending_response(self):
        responses = [
            '<FlexStatementResponse><Status>Success</Status><ReferenceCode>123</ReferenceCode></FlexStatementResponse>',
            '<?xml version="1.0"?><FlexStatementResponse><ErrorCode>1019</ErrorCode></FlexStatementResponse>',
            '<FlexQueryResponse><FlexStatements/></FlexQueryResponse>',
        ]
        with patch.object(journal, '_http_get', side_effect=responses) as get, patch.object(journal.time, 'sleep'):
            result = journal.fetch_flex_report('test-token', '123')
        self.assertEqual(get.call_count, 3)
        self.assertTrue(result.startswith('<FlexQueryResponse>'))

    def test_unknown_error_is_sanitized(self):
        self.assertEqual(journal.FlexError('secret').code, 'fetch')
