# PR → inbox 接続：本番反映の手順と止め方・戻し方

対象：`scripts/pr_to_inbox.py`、`scripts/draft_postcheck.py`、`scripts/run_handoff.sh`
（productivity-hub のレビュー済み記事PRを、blog-pipeline の inbox へ下書きとして渡す）

この文書は手順の案です。②以降の各段は Owner の GO が必要です（配置・ラベル作成・`--apply`・cron 登録・サービス操作）。

## 決まったこと

- 下書きの事後確認（`draft_postcheck`）の結果は **PR コメントだけ**に書く。Slack には送らない（Owner 判断 2026-12-15）。コードからも Slack 送信を外した。
- 書き込みを伴う実行（`--apply`）は **`scripts/run_handoff.sh` からだけ**受け付ける。2つの工程を1つのロックの下で順に実行し、全出力を1つのログに残す。手動でも cron でも同じ入口を使う。dry run は各スクリプトを直接起動してもよい。

## 手順（各段で止められる）

1. **VPS の読み取り確認**（書き込みなし。PC がつながる回に実施）
   - パイプラインの実行ユーザー（リポジトリの service は `User=bot`、手順書は `blogpipe`。どちらが正か）
   - そのユーザーで `gh api` が通るか
   - venv に Pillow があるか（なければ全件 FAIL で止まる＝安全側）
   - WP にカテゴリ「基礎知識」があるか、`taxonomy.py` でどう解決されるか
   - VPS 版 `config.py` に `db_path`・`inbox_dir` があるか、サービスが動いているか
   - `flock` コマンドがあるか（util-linux）
2. **配置**：`/opt/blog-pipeline/scripts/` に `__init__.py`（なければ）、`pr_to_inbox.py`、`draft_postcheck.py`、`run_handoff.sh`（実行権限付き）。`app/`・WP のユーザー・権限は変えない。
3. **手動 dry run**：`cd /opt/blog-pipeline && sudo -u <実行ユーザー> env P2I_CONTENT_PREFIX=work scripts/run_handoff.sh`
   → `var/log/pr_to_inbox.log` に両工程の結果が出る。書き込みなし。
4. **ラベル作成**：productivity-hub に `ready-to-draft` と `drafted`。最初は #102 にだけ `ready-to-draft`。
5. **1本だけ手動 apply**：`... scripts/run_handoff.sh --apply`。WP の下書きは番長／Owner が目視。
6. **cron 登録**（案。実行ユーザーの crontab）：

   ```
   */15 * * * * cd /opt/blog-pipeline && P2I_CONTENT_PREFIX=work P2I_MAX_TOTAL=5 scripts/run_handoff.sh --apply
   ```

   - ロック：`var/pr_to_inbox.lock`。前の回や手動実行が終わっていなければ、その回は何もせず `skip: locked` をログに残して終わる（終了コード 75）。
   - ログ：`var/log/pr_to_inbox.log`。回ごとに `start`／`end pr_to_inbox=<rc> draft_postcheck=<rc>` の行が付く。
   - 前段（受け渡し）が失敗しても、後段（事後確認：WP は読み取りのみ）は実行する。どちらかが失敗すれば終了コードは非 0。

**上限**：累計 5 本（`P2I_MAX_TOTAL`、ledger の件数で数える）・1 回 5 本・すべて下書き。PASS は現在の head と一致する版だけ有効で、後から REVISE／BLOCKED が付けば無効。引き上げは 5 本の下書き表示を確認したあと、Owner が環境変数を変える。

## 止め方

1. **cron の行を外す**（即時。以後の受け渡しと事後確認が止まる）。
2. 実行中の回があれば終わるのを待つ：`flock var/pr_to_inbox.lock true` が戻れば、走っている回はない。
3. 1 本だけ止めたいときは、その PR から `ready-to-draft` を外す（cron は残してよい）。

### 停止前に inbox へ渡った ZIP の扱い

cron を止めても、**inbox に置かれた ZIP は blog-pipeline の watcher が処理を続ける**（別のサービスのため）。止めたい理由に応じて選ぶ：

| 状況 | 扱い |
|---|---|
| 渡った記事はそのまま下書きにしてよい | 何もしない。下書きになったあと、`scripts/run_handoff.sh`（dry run）で事後確認の結果を見られる |
| まだ処理されていない ZIP を下書きにしたくない | inbox の ZIP を inbox の外の退避フォルダへ**移動**する（削除しない）。ただし watcher が既に取り込んでいれば、queue DB に job が残る。job の扱いは Owner 判断 |
| 受け渡しそのものに問題がある | blog-pipeline サービスの停止まで含めて Owner 判断（サービス操作は Owner Gate） |

どの場合も、先に **ledger と inbox・queue DB を突き合わせて記録**する：ledger の各 `zip_name` について、inbox に残っているか、queue DB の `jobs`（`file_path` が一致する行）の `state`・`wp_post_id` は何か。

## 戻し方

- **ledger（`var/pr_to_inbox.json`）は削除しない。** 既に渡した版の重複防止と、累計上限の根拠だからです。
  - 戻すときは、日時付きでコピーを取って退避する（例：`cp -p var/pr_to_inbox.json var/backup/pr_to_inbox.<日時>.json`）。元の場所のファイルも残す。
  - 退避したものと、queue DB の job・WP の下書き ID を照合できる状態にしておく。
- 再開するときは **同じ ledger を引き継ぐ**。ledger を空にして上限や重複判定を初期化することは、Owner の判断なしにはしない。
- 外すのはスクリプト（`run_handoff.sh` と 2 つの `.py`）と cron の行。ロック・ログのファイルは残してよい。
- 作られた **WP の下書きは残る**。削除するかは Owner 判断（削除は Owner Gate）。

## 未確認（2026-12-15 時点）

手順 1 の項目すべて。VPS に届く回で確認し、推測では埋めない。
