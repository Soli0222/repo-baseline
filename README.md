# repo-baseline

`repo-baseline` topic が付いた、archived でない `Soli0222` 所有のリポジトリを基準設定に揃える。fork も対象にする。リポジトリの作成・削除や Terraform state は扱わない。

## 基準設定

設定値は [`baseline.yaml`](baseline.yaml) を参照する。マージ方式、マージ後のブランチ削除、public リポジトリの secret scanning と push protection、および下記の Ruleset を管理する。`mk-stream` と `spotify-nowplaying` の scanning 無効設定は例外として維持する。

`required_checks` に明記した public リポジトリに `baseline-protect-<branch>` を適用する。チェック名のリストは `main` を対象とし、`branch: master` と `checks` を明記すれば `master` を対象にできる。設定したブランチが実際の既定ブランチと一致しない場合はスキップする。保護対象への変更は PR と GitHub Actions の必須チェックを通す。Ruleset で許可するマージ方式は、そのリポジトリの実効設定（`overrides` を反映した `allow_merge_commit` / `allow_squash_merge` / `allow_rebase_merge`）と一致させる。既定は squash merge のみ。`summaly` は upstream の取り込みで upstream を親に残すため、マージコミットも許可する。承認と最新化は不要、bypass・ブランチ削除・force push は禁止。別名の Ruleset には触れない。

GitHub Actions（App ID 15368）を bypass にする案は、現環境の Ruleset API に HTTP 422 で拒否されたため撤回した。chart の patch 採番は Release PR 内で行う（下記 route B）。保護を弱めたり、App の鍵を各リポジトリに配布したりしない。

`required_checks` を変更する場合は、全 PR で走る一意なチェック名をリポジトリの Actions で確認する。`paths` 付きの workflow や release 用 job を必須にしない。

description、homepage、topics、visibility、`has_*`、default branch、secrets は変更しない。`repo-baseline` topic や `required_checks` の登録を外しても、以前に適用した設定や Ruleset は削除しない。

## 認証

専用の baseline GitHub App を使用する。

- Repository permissions: **Administration: Read and write**、**Metadata: Read-only**
- Webhook: 無効
- インストール先: Soli0222、All repositories
- Actions secrets（このリポジトリだけ）: `BASELINE_CLIENT_ID`、`BASELINE_PRIVATE_KEY`

workflow は `owner` を明示してインストール先全体のトークンを作り、`permission-administration: write` に権限を限定する。App の秘密鍵は他のリポジトリに配布しない。

## 実行

`reconcile.yaml` は毎日 03:17 UTC と手動で実行する。main ブランチ以外では実行しない。結果はログと Actions の Summary に表示する。

- 定期実行は Repository variable `RECONCILE_APPLY` が `true` のときだけ適用する。未設定または `false` なら dry-run。
- 手動実行は `mode=dry-run`（既定）と `mode=apply` を選ぶ。定期実行の変数に関係なく、指定した mode に従う。
- 差分のある設定だけ PATCH し、管理する Ruleset がない場合は作成、異なる場合は更新する。適用後に GET し、古い値が返る場合は読み取りだけを最大 4 回（待機時間は計 7 秒）試す。差分が残れば失敗として扱い、書き込みは再試行しない。
- 現在値が API に表示されない場合は `?` を表示する。`?` は実際のドリフトが確認できたという意味ではない。Administration 権限のある App で再確認する。
- 途中のリポジトリで API エラーになっても残りを処理し、最終的に失敗を返す。途中まで適用された変更を自動では戻さない。
- 一覧取得後に topic が外れた、archive された、所有者が変わった場合は、詳細取得時に検出してスキップする。

```bash
# 読み取りだけ
gh workflow run reconcile.yaml -R Soli0222/repo-baseline -f mode=dry-run

# 差分を確認した後に適用
gh workflow run reconcile.yaml -R Soli0222/repo-baseline -f mode=apply
```

topic の移行 workflow と reconcile は同じ concurrency group を使い、同時に設定を書き換えない。ただし GitHub UI などからの同時編集との原子的な排他はできない。

## 初回導入

1. baseline App を作成・インストールし、上記の secrets を登録する。`RECONCILE_APPLY=false` にする。
2. 既存の Terraform 管理を解除する。pke の管理解除構成で plan が **forget 64 件だけ**であることを確認し、ローカルで apply する。`terraform state list` が空になるまで、この reconciler の apply は行わない。
3. topic 移行の dry-run を確認する。既存の `renovate` topic が付いた所有リポジトリだけが対象になる。他の topic は残す。
4. topic を移行する。もう一度実行すると対象は 0 件になる。移行中に失敗した場合も同じコマンドで残りを処理できる。
5. reconcile の dry-run を確認してから手動 apply する。再度 dry-run し、差分が 0 件になったことを確認する。
6. `RECONCILE_APPLY=true` にして定期適用を有効にする。

```bash
gh workflow run migrate-topics.yaml -R Soli0222/repo-baseline -f apply=false
# Summary で対象と topic の変更内容を確認してから
gh workflow run migrate-topics.yaml -R Soli0222/repo-baseline -f apply=true

gh workflow run reconcile.yaml -R Soli0222/repo-baseline -f mode=dry-run
# Summary を確認してから
gh workflow run reconcile.yaml -R Soli0222/repo-baseline -f mode=apply
gh workflow run reconcile.yaml -R Soli0222/repo-baseline -f mode=dry-run
# 差分 0 を確認してから
gh variable set RECONCILE_APPLY -R Soli0222/repo-baseline --body true
```

各 `gh workflow run` は完了を待たずに戻る。**1 行ごとに Actions で完了と Summary を確認してから次へ進む。** topic 変更 API は全 topic を置き換えるため、移行中の手動 topic 編集は避ける。

## ローカル開発

Python 3.12 以上を使用する。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/reconcile.py --validate
python -m unittest discover -s tests -v

# gh のログイン情報で読み取り専用の実機確認
GITHUB_TOKEN="$(gh auth token)" python scripts/reconcile.py
GITHUB_TOKEN="$(gh auth token)" python scripts/migrate_topics.py
```

移行前の確認だけは `scripts/reconcile.py --topic renovate` で旧 topic を選べる。`--topic` と `--apply` の併用は禁止している。

テストは一時的なローカル HTTP サーバーに対して実際の CLI を実行する。実 GitHub への書き込みは行わない。

## 集中実行 Renovate

`renovate-global.json` は owner と topic で対象を絞り、各リポジトリの設定をそのまま読む。設定のないリポジトリは処理せず、onboarding PR も作らない。fork の summaly も対象にする。既存の branch prefix と App は変えないため、既存の更新 PR を引き継ぐ。

Renovate App の `RENOVATE_CLIENT_ID` と `RENOVATE_PRIVATE_KEY` をこのリポジトリだけに登録する。新しい鍵を使っても、全リポジトリの移行と release の切り替えが完了するまでは古い鍵を無効化しない。

- 手動実行: `scope=pilot` は shared-workflows だけ、`scope=all` は対象全体。既定は `mode=dry-run`（Renovate の `dryRun=full`）。
- 定期実行: `RENOVATE_ENABLED=true` のときだけ 3 時間ごとに対象全体へ適用する。移行完了まで `false` または未設定にする。
- apply 前に対象の `.github/workflows/renovate.yaml` / `renovate.yml` が残っていないことを確認し、1 件でもあれば書き込みを止める。並行運用はしない。
- pke の post-upgrade command の許可パターンは workflow の `RENOVATE_ALLOWED_COMMANDS` に引き継ぐ。

```bash
# まずは既存 workflow を残したまま読み取り専用で確認
gh workflow run renovate.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=dry-run
# shared-workflows の旧 Renovate workflow 削除をマージし、旧 run の終了を確認してから
gh workflow run renovate.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=apply
# pilot の PR / dashboard 更新を確認し、残りの旧 workflow 削除をマージしてから
gh workflow run renovate.yaml -R Soli0222/repo-baseline -f scope=all -f mode=apply
# 全体の実行結果を確認してから
gh variable set RENOVATE_ENABLED -R Soli0222/repo-baseline --body true
```

旧 workflow の削除前に始まった run は、削除をマージしても止まらない。切り替え時は既存 run の終了を待つか、明示的にキャンセルしてから apply する。

共通の Renovate preset は `default.json`。`"extends": ["github>Soli0222/repo-baseline"]` で recommended 設定、脆弱性アラート PR への `security` ラベル、共通運用設定（`timezone`・`semanticCommits`・`rangeStrategy: bump`・PR 上限 20/10）、npm・Go モジュール・GitHub Actions・Docker の3日待機、GitHub Actions・Go モジュール・npm・Docker のコミットメッセージ形式を取り込める。automerge も preset で一元管理し、非 major 更新は platform automerge（GitHub の auto-merge）で必須チェック通過後にマージし、major 更新は `automerge: false` + `major-update` ラベルで手動レビュー対象にする。npm は Renovate の `security:minimumReleaseAgeNpm` を使う。Docker は公開日時が取得できる更新のみ待機し、GitHub の脆弱性アラートに対する修正 PR は待機対象外。この preset を継承しない既存リポジトリの設定は変更しない。

用途別の追加 preset も同じリポジトリで配る。`github>Soli0222/repo-baseline:chart-app`（Helm chart の image tag 追従・`bumpVersions` による chart version の patch 採番・経路 B の automerge と chart major の手動レビュー）、`github>Soli0222/repo-baseline:node-track`（Node.js の latest stable 追従とセキュリティ更新の即時化、Docker variant の分離）、`github>Soli0222/repo-baseline:go-toolchain`（go.mod の go directive の検出と go・toolchain・golang image の 1 PR グループ化）を、必要に応じて `extends` に加える。

## release の集中管理

release App の `RELEASE_CLIENT_ID` / `RELEASE_PRIVATE_KEY` をこのリポジトリだけに登録する。権限は Contents / Issues / Pull requests の write、Checks / Commit statuses の read。App は所有リポジトリ全体にインストールする。

- `release-prs.yaml`: 毎日 04:11 UTC に release PR だけを作成・更新する。release 自体は作らない。`release-please-config.json` のある管理対象を選び、既定ブランチを API から取得する。summaly の `psr` / `psr-node` に対応する。
- Release PR が chart の `appVersion` を更新するときは、`charts/<name>/Chart.yaml` の `version` を既定ブランチ基準で patch +1 して同じ PR に含める（route B、1 PR 完結）。chart を持たないリポジトリと、設定で `$.version` を既に更新しているリポジトリは対象外。オープン中の Release PR の chart version が期待値からズレていたら（route A 時代の PR や別 PR による chart 更新後）、body が不変でも PR を更新する。shared-workflows の `chart-guard.yaml`（route B）と `publish-chart.yaml`（Case 2）がそのまま通るため、各リポジトリ側の変更は不要。
- `release-merge.yaml`: 日曜 07:00 JST に週次マージする。release-please のブランチ、`autorelease: pending`、非 draft、新 release App または移行前の `pke-renovate` bot 作成という条件をすべて要求する。複数候補ならエラー。check が1つ以上あり、すべて完了して SUCCESS / NEUTRAL / SKIPPED、merge state が CLEAN の場合だけ、検証した head SHA を指定して squash merge する。
- GitHub が merge state を計算中（UNKNOWN）のときだけ、読み取りを最大4回、待機時間合計7秒で再試行する。最後に取得したSHAとchecksで判定し、UNKNOWNのままならマージしない。書き込みは再試行しない。
- 両 workflow は共通 concurrency group を使う。手動実行は `scope=pilot`（emoji-renderer）または `scope=all`、あるいは `repository` で管理対象 1 リポジトリ（例: `summaly`）だけを指定できる。`repository` は `scope` と併用不可、未指定や誤った名前はエラー（pilot / all へのフォールバックなし）。既定は `scope=pilot`、`mode=dry-run`。定期実行は `RELEASE_ENABLED=true` のときだけ有効で、常に `scope=all` 相当。
- apply 時は旧 weekly-release、App 鍵の参照、PR 作成が有効な release-please action、v1 release-pipeline が残る対象への書き込みを拒否する。他の対象は処理を続け、最後にエラーを返す。
- 各アプリは shared-workflows v2 と GITHUB_TOKEN で release を作成し、同じ run の後続 job で公開する。CLI もタグイベントには依存せず `needs` で公開をつなぐ。
- 移行時は旧 run の終了を確認してから apply する。全対象での動作確認が済むまで `RELEASE_ENABLED` は未設定または false のままにする。

```bash
gh workflow run release-prs.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=dry-run
# 1 リポジトリだけを対象にするとき
gh workflow run release-prs.yaml -R Soli0222/repo-baseline -f repository=summaly -f mode=dry-run
# pilot の呼び出し側移行後に実行
gh workflow run release-prs.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=apply
gh workflow run release-merge.yaml -R Soli0222/repo-baseline -f repository=summaly -f mode=dry-run
# CI と対象を確認してから
gh workflow run release-merge.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=apply
```

ローカル検証は Python テストに加えて `npm ci --ignore-scripts && npm test` を実行する。fork プラグインは summaly の既存実装と回帰テストを引き継いでいる。

## chart 版上げの緊急リカバリ

`chart-prs.yaml` は既存の release App で chart の patch 版上げ PR を作成・更新し、チェック完了後に squash merge する。通常のリリースでは Release PR が `appVersion` と `version` を同時に採番する（route B）ため、定期実行は廃止した。この workflow は route B の適用漏れや失敗を個別に回収する緊急用手動実行専用。公開先は public リポジトリの `oci://ghcr.io/<owner>/charts` に限る。新しい App 権限、PAT、鍵の配布は不要で、Ruleset の bypass は使わない。

- `workflow_dispatch` のみ。`scope=pilot`（emoji-renderer）/ `scope=all`、または `repository` で管理対象 1 リポジトリだけを指定できる（併用不可、既定は `scope=pilot`、`mode=dry-run`）。既定ブランチの main / master は各対象の API 応答から取得する。
- 対象は owner / topic / archived / public を再確認し、すべての公開用 reusable workflow 呼び出しに `chart-bump-via-pr: true` が明記されたリポジトリだけに絞る。未移行の呼び出し元には書き込まない。複数の chart を1リポジトリから公開する構成や、動的な chart パスは対象外。
- `chart-release` は既定ブランチへの `charts/**`、`<chart-dir>/**` または `<chart-dir>/Chart.yaml` の push で動く必要がある。`paths-ignore` / `branches-ignore` を使う構成は対象外。App が作った PR では通常の CI が走り、マージ後の push で既存の chart 公開が動く。
- Git と OCI を Helm package 後の内容で比較する。公開済み版との差が root Chart.yaml の appVersion だけなら、Chart.yaml の version だけを patch で1つ上げる。Git の版が未公開なら PR は不要で、既存の publish workflow に任せる。OCI の版が先行している場合や、同じ版で chart の内容も変わっている場合はエラーにする。image の存在確認と publish は引き続き各アプリの publish workflow が行う。
- PR ブランチは `chart-version--branches--<default-branch>`。作成者が release App の bot で、同じリポジトリ内の非 draft PR、差分が Chart.yaml の patch 版上げだけ、という条件を毎回確認する。手動編集や他のファイル変更があれば触らない。
- 新しい appVersion が来たら同じ PR を更新する。新しい既定ブランチと古い PR head を親にした commit を作るため force push は不要。既定ブランチには直接 push しない。PR 作成前に処理が中断しても、App 所有・version 変更だけの孤立ブランチなら再開できる。閉じた PR のブランチが残っている場合は自動再作成せずエラーにする。
- check が1つ以上あり、すべて完了して SUCCESS / NEUTRAL / SKIPPED、merge state が CLEAN の場合だけ、確認済みの head SHA を指定してマージする。チェック待ちなら次回実行まで保留する。PR 更新後の古い head や、検証中に既定ブランチが動いた場合はマージしない。
- chart の集中処理内だけで排他する。週次 release merge とは concurrency group を分けている。

### 導入順と停止位置

1. shared-workflows の対応版を新しいタグで公開する。公開済みタグは動かさない。`chart-bump-via-pr` の既定値は `false` なので、既存の呼び出し元は従来どおりに動く。
2. この集中 workflow を導入する。対象がまだ opt-in していなければ書き込みはない。
3. pilot の `chart-release`、`release-pipeline`、`release-retry`、直接の `publish-chart` 呼び出しをすべて対応タグに更新し、次を指定する。公開と PR の各 CI を確認する。

   ```yaml
   with:
     chart-bump-via-pr: true
   ```

4. `scope=pilot, mode=dry-run` の対象と版上げ内容を確認してから `apply` する。PR の CI とマージ後の chart 公開を確認して、残りの呼び出し元へ展開する。新しい必須チェックや保護の例外は追加しない。

```bash
gh workflow run chart-prs.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=dry-run
# 完了後の Summary を確認してから実行する
gh workflow run chart-prs.yaml -R Soli0222/repo-baseline -f scope=pilot -f mode=apply

# ローカルも既定は読み取り専用。Helm を PATH に置く
RELEASE_APP_SLUG=pke-release-app GITHUB_TOKEN="$(gh auth token)" python scripts/chart_prs.py prs
```

`python -m unittest discover -s tests -v` は模擬 API、実際の CLI、Helm package による比較を検証する。Helm 未導入時は package 比較テストが skip になるため、CI では Helm を導入して実行する。実 GitHub / GHCR への書き込みはしない。
