# MTK META FileOperation Tool

## 主な機能

- Preloader（`0E8D:2000`）からMETAモードへ自動移行
- META（`0E8D:2007`）への直接接続
- ファイル一覧、情報表示、検索、読み出し
- NVRAMのバックアップ・復元
- METAモードからの再起動
- 端末のpolicyによって操作許可範囲は異なります。

## セットアップ

```bash
python -m pip install -r requirements.txt
```

## 使用例

Preloaderから接続する場合は `--pl`、METAへ直接接続する場合は `--meta` を指定します。

```bash
python mtk_meta_fs.py --pl fs ls -l /
python mtk_meta_fs.py --pl fs pull /system/build.prop ./build.prop
python mtk_meta_fs.py --meta fs push ※限定的
python mtk_meta_fs.py --pl nvram backup ./nvram_backup
python mtk_meta_fs.py --meta nvram restore ./nvram_backup --yes
python mtk_meta_fs.py --meta reboot
```
