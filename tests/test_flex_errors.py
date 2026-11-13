import unittest
from unittest.mock import patch
import trade_journal as journal


class FlexErrorsTests(unittest.TestCase):
    def test_period_override_is_sent_only_when_requested(self):
        send = '<FlexStatementResponse><Status>Success</Status><ReferenceCode>123</ReferenceCode></FlexStatementResponse>'
        for period in (None, 10):
            with patch.object(journal, '_http_get', return_value=send) as get:
                with self.assertRaises(journal.FlexPending):
                    journal.fetch_flex_report('test-token', '123', max_wait=0, period_days=period)
            self.assertEqual('&p=10' in get.call_args.args[0], period == 10)

    def test_pending_report_can_resume_without_new_send_request(self):
        send = '<FlexStatementResponse><Status>Success</Status><ReferenceCode>123</ReferenceCode></FlexStatementResponse>'
        with patch.object(journal, '_http_get', return_value=send):
            with self.assertRaises(journal.FlexPending) as pending:
                journal.fetch_flex_report('test-token', '123', max_wait=0)
        with patch.object(journal, '_http_get', return_value='<FlexQueryResponse/>') as get, patch.object(journal.time, 'sleep'):
            journal.fetch_flex_report('test-token', '123', report_job=pending.exception.job)
        self.assertEqual(get.call_count, 1)
        self.assertIn('/GetStatement?', get.call_args.args[0])
        self.assertIn('q=123', get.call_args.args[0])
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

    def test_uses_lowercase_report_url_and_spaces_requests(self):
        responses = [
            '<FlexStatementResponse><Status>Success</Status><ReferenceCode>123</ReferenceCode><url>https://gdcdyn.interactivebrokers.com/Universal/servlet/FlexStatementService.GetStatement</url></FlexStatementResponse>',
            '<FlexQueryResponse/>',
        ]
        with patch.object(journal, '_http_get', side_effect=responses) as get, patch.object(journal.time, 'sleep') as sleep:
            journal.fetch_flex_report('test-token', '123')
        self.assertTrue(get.call_args.args[0].startswith('https://gdcdyn.interactivebrokers.com/Universal/servlet/FlexStatementService.GetStatement?'))
        self.assertGreaterEqual(sleep.call_args.args[0], 7)

    def test_untrusted_report_url_never_receives_token(self):
        response = '<FlexStatementResponse><Status>Success</Status><ReferenceCode>123</ReferenceCode><url>https://example.com/steal</url></FlexStatementResponse>'
        with patch.object(journal, '_http_get', return_value=response) as get:
            with self.assertRaises(journal.FlexError):
                journal.fetch_flex_report('test-token', '123')
        self.assertEqual(get.call_count, 1)
