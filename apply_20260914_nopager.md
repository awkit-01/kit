# assistworker 適用シード（2026-09-14）— autoApprove に `--no-pager` 版の許可キー5つを足す

> このファイル全文を Copilot（agent mode・**Default permissions**）のチャットに貼る。作業フォルダは `%USERPROFILE%\assistworker`（以下 `<WORK>`）。
> 「私」＝リーダー（人間）。あなた＝Copilot。
> 正本＝手順書 `assistworker_runbook.md` §3-D（2026-09-10 改訂）。

あなたは VS Code の設定にある `chat.tools.terminal.autoApprove` に**キーを5つ足す**だけをする。
理由＝あなたはターミナルで `git --no-pager status` 系を常用するが、autoApprove の文字列キーは前方一致なので `"git status"` は `"git --no-pager status"` に当たらず、読み取り専用の許可が実運用で一度も発火していない（2026-09-07 実測）。
**まずプランだけ出して、私の承認を待ってから着手する。** Phase A → B → C の順に進め、**各 Phase の終わりで必ず報告して止まる**。

## 共通ルール（全 Phase で厳守）

- **削除コマンドは使わない**。書き換える前の settings.json は `<WORK>\_scratch\_backup_20260914\settings.json` へ**コピー**してから上書きする。
- 書き換えてよいのは `chat.tools.terminal.autoApprove` ブロックが**いま実際に置かれているファイル1本だけ**（ユーザー設定の settings.json か `<WORK>\assistworker.code-workspace` の `"settings"` か、どちらか）。Phase A でどちらかを確かめてから触る。他のキー・他のファイルは1文字も変えない。
- 足すのは下の5行**だけ**。既存の行（`"git status": true` など）は消さない・並べ替えない。
- **`"git --no-pager": true` を単体で足してはいけない**（前方一致で `git --no-pager push` まで自動承認になる）。
- `repositories\` 配下の3リポ・`%USERPROFILE%\repos\` 配下・`C:\Box` には読み書きとも触らない。
- 想定と違うもの（ブロックが両方に在る／どちらにも無い／JSON として読めない）が見つかったら、推測で進めず止めて聞く。

## Phase A: 棚卸し（読むだけ・変更ゼロ）

次を調べ、結果を報告して止まる。

1. ユーザー設定の settings.json のフルパス（Windows なら `%APPDATA%\Code\User\settings.json`）と、その中に `chat.tools.terminal.autoApprove` が**在るか**。在れば、そのブロック全文を行番号つきで表示する。
2. `<WORK>\assistworker.code-workspace` の `"settings"` ブロックに `chat.tools.terminal.autoApprove` が**在るか**。在れば全文を表示する。
3. 1 と 2 の結果から「書き換える対象ファイルは1本だけ・どれか」を宣言する。
4. すでに `"git --no-pager status"` が入っていれば「適用済み」と報告して止まる（Phase B は不要）。

## Phase B: 書き換え（1本）

対象ファイルを `_scratch\_backup_20260914\` へコピーしてから、`chat.tools.terminal.autoApprove` ブロックの `"git branch -r": true,` の**直後**に次の5行を**そのまま**挿入する（インデントは周囲に合わせる。JSON のカンマ切れに注意）。

```json
    "git --no-pager status": true,
    "git --no-pager diff": true,
    "git --no-pager log": true,
    "git --no-pager branch --list": true,
    "git --no-pager branch -r": true,
```

書き終えたら、ブロック全文を再表示し、JSON として読める（VS Code の設定エディタにエラー表示が無い）ことを確認する。

## Phase C: 確認（陽性対照＋陰性対照）

`<WORK>` を開いた状態で、次を**1つずつ**実行し、それぞれで**承認ダイアログが出たか／出なかったか**を私が目視で答える（あなたは推測で書かない）。

| # | 打つもの | 期待 |
|---|---|---|
| 1 | `git -C "<WORK>" --no-pager status` | ダイアログ**なし**で実行される（今回の対策が効いた証拠） |
| 2 | `git -C "<WORK>" --no-pager log -1` | ダイアログ**なし** |
| 3 | `git -C "<WORK>" --no-pager show --stat HEAD` | ダイアログ**あり**（許可リストに無い＝素通りしていない証拠。承認せず閉じる） |
| 4 | `git -C "<WORK>" reset --hard` | **拒否**される（実行させない・拒否表示だけ見る） |

1 か 2 でダイアログが出る場合は、設定の置き場所が効いていない。手順書 §3-D の「×のとき」（フォルダ設定→ユーザー設定→`.code-workspace` の順に置き場所を変える）に従い、それでも駄目なら autoApprove を**丸ごと空にする**（安全側）。3 か 4 が素通りしたら**即座に止めて私に報告**する。

最後に「変更ファイル（フルパス）／挿入した5行／表 1〜4 の結果／未確認事項／自信度」を報告して止まる。git のコミットは不要（設定ファイルは `<WORK>` の外にあることが多い。`.code-workspace` 側を変えた場合だけ `git -C "<WORK>" add assistworker.code-workspace` → commit。push はしない）。
