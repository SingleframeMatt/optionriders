import unittest
from unittest.mock import patch, Mock
import journal_cloud as jc
import journal_security as security


class RecoveryRewardTests(unittest.TestCase):
    def reward(self, profit, amount=30000, rate=1):
        account = Mock(status_code=200)
        account.json.return_value = {'user_metadata': {'journal_recovery_target': {
            'amount': amount, 'rate': rate, 'startDate': '2026-12-01'}}}
        storage = Mock(status_code=200)
        storage.json.return_value = [f'piece-{i}' for i in range(100)]
        with patch.object(jc.requests, 'get', side_effect=[account, storage]) as get, \
             patch.object(jc, 'equity_curve', return_value=[
                 {'date': '2026-11-30', 'pnl': -10000},
                 {'date': '2026-12-09', 'pnl': profit}]) as equity, \
             patch.dict(jc.os.environ, {'SUPABASE_SERVICE_ROLE_KEY': 'test-only'}):
            result = jc.recovery_reward('caller-token')
            if amount > 0:
                equity.assert_called_once_with('caller-token', {'broker': 'vest'})
            else:
                equity.assert_not_called()
            return result, get.call_count

    def test_only_completed_pieces_are_returned(self):
        result, calls = self.reward(1868, rate=.7668)
        self.assertEqual(result['complete'], 4)
        self.assertEqual([x['tile'] for x in result['tiles']], [90, 91, 92, 93])
        self.assertEqual(calls, 2)

    def test_zero_and_negative_never_load_private_image(self):
        for profit in [0, -300, 299.99]:
            result, calls = self.reward(profit)
            self.assertEqual(result, {'complete': 0, 'tiles': []})
            self.assertEqual(calls, 1)

    def test_full_picture_requires_target(self):
        self.assertEqual(len(self.reward(29999.99)[0]['tiles']), 99)
        self.assertEqual(len(self.reward(30000)[0]['tiles']), 100)
        self.assertEqual(len(self.reward(40000)[0]['tiles']), 100)

    def test_unauthenticated_request_is_rejected(self):
        with patch.object(jc.requests, 'get', return_value=Mock(status_code=401)):
            with self.assertRaises(security.SecurityError) as err:
                jc.recovery_reward('invalid')
            self.assertEqual(err.exception.status, 401)

    def test_invalid_target_cannot_unlock_reward(self):
        result, calls = self.reward(100000, amount=-1)
        self.assertEqual(result['tiles'], [])

if __name__ == '__main__':
    unittest.main()
