# MTK META FileOperation Tool v1.3.2

PC-side utility for switching a MediaTek Preloader device to META mode, connecting directly to META, using FileOperation, backing up/restoring NVRAM, and requesting a reboot.

## Setup

```bash
python -m pip install -r requirements.txt
```

On Windows, install a working MTK CDC-ACM serial driver. On Ubuntu, grant the current user access to the target serial device.

## Connection modes

- `--pl`: detect USB `0E8D:2000`, request META mode, then reconnect to `0E8D:2007`.
- `--meta`: skip Preloader and connect directly to USB `0E8D:2007`.

## Filesystem commands

Supported commands: `ls`, `stat`, `find`, `du`, `cat`, `hash`, `pull`, `push`, `touch`, and `id`.

```bash
python mtk_meta_fs.py --pl fs ls -l /
python mtk_meta_fs.py --meta fs stat /system/build.prop
python mtk_meta_fs.py --pl fs pull /system/build.prop ./build.prop
python mtk_meta_fs.py --meta fs pull -r /data/nvram ./nvram_backup
python mtk_meta_fs.py --meta fs hash /system/build.prop
python mtk_meta_fs.py --pl fs push --yes ./file.bin /data/local/tmp/file.bin
```

`push` and `touch` modify the device and require `--yes`. FileOperation does not provide shell execution, `mkdir`, delete, or permission-changing operations. Recursive push requires destination directories to exist on the device.

## NVRAM backup and restore

```bash
python mtk_meta_fs.py --pl nvram backup ./nvram_backup
python mtk_meta_fs.py --meta nvram restore ./nvram_backup --yes
```

Backup saves AllMap (file ID 0) and AllFile (file ID 1). Restore requires both files and `--yes`. A failed restore cannot be automatically rolled back.

## Reboot

```bash
python mtk_meta_fs.py --meta reboot
python mtk_meta_fs.py --pl reboot
```

The command sends FT module ID 118 with `delay=0` and `dummy=0`. No confirmation frame is expected. This requests Android reboot but does not clear persistent META boot-selection flags.

## SYSENV status

There is intentionally no `sysenv` CLI command in this tool. Although the SYSENV shared-library implementation has been reverse-engineered, a complete, device-verified key list, argument contract, and reliable usage samples are not available. To avoid exposing an uncertain command, SYSENV is not registered in the CLI and no SET operation is provided. The PDF under `docs/` is analysis reference material only; it does not describe a supported tool command.

## Tests

```bash
python -m unittest discover -s tests -v
```

Tests use simulated transports and do not guarantee operation on physical hardware.
