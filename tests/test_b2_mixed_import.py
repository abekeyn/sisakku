"""修正が必要な送り状が混ざる場合を、外部接続せずに検証する。"""

import tempfile
import unittest
from unittest.mock import patch

from lib import b2_fetch


class B2MixedImportTest(unittest.TestCase):
    def test_valid_rows_reach_print_confirmation_without_opening_editor(self):
        def open_b2(_ctx, page, _code, _password):
            page.set_content("""
                <button>外部データから発行</button>
                <select><option>確認用</option></select>
                <input type="file">
                <button onclick="document.querySelector('#results').hidden = false">取込み開始</button>
                <section id="results" hidden>
                    <p>取込み件数 3件　発行可能件数 2件　修正必要件数 1件</p>
                    <table><tbody>
                        <tr><td>1</td><td><input type="checkbox" checked><button>編集</button></td></tr>
                        <tr><td style="background:red">2</td><td><input type="checkbox">
                            <button onclick="document.querySelector('#overlay').hidden = false">編集</button></td></tr>
                        <tr><td>3</td><td><input type="checkbox" checked><button>編集</button></td></tr>
                    </tbody></table>
                    <button onclick="if (document.querySelectorAll('input:checked').length === 2) {
                        this.textContent = '印刷内容の変更';
                    }">印刷内容の確認へ</button>
                    <div id="overlay" hidden style="position:fixed; inset:0; background:white">
                        登録内容を訂正の上、再度実行してください
                        <button>閉じる</button>
                    </div>
                </section>
            """)
            return page

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("tempfile.gettempdir", return_value=tmp),
            patch.object(b2_fetch, "_yamato_creds", return_value=("fake", "fake")),
            patch.object(b2_fetch, "_launch_chromium", side_effect=lambda pw, _: pw.chromium.launch()),
            patch.object(b2_fetch, "_login_and_open_b2", side_effect=open_b2),
            patch.object(b2_fetch, "_read_b2_fix_reason") as read_reason,
            patch.object(b2_fetch, "_shot", return_value=""),
        ):
            result = b2_fetch.issue_and_print(b"name\r\n", pattern="確認用", explore=True)
        read_reason.assert_not_called()
        self.assertFalse(result["issued"])
        self.assertIn("印刷内容の確認まで到達", result["message"])
        self.assertIn("2件・発行はしていません", result["message"])
        self.assertIn("⚠ 1件は修正が必要なため保留（取込み結果のNo. 2）", result["message"])


if __name__ == "__main__":
    unittest.main()
