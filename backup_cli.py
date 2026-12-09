"""Explicit offline CLI for the encrypted backup prototype.

Never runs automatically. Backups and restores are sensitive, require separate
key custody, and are not approved for production without operational review.

إصلاح L38: تصنيف أخطاء برموز خروج مميزة بدل رسالة عامة واحدة —
0 نجاح، 1 خطأ غير معروف، 2 خطأ نسخة احتياطية (BackupError)،
3 خطأ قيم/تحقق (ValueError)، 4 خطأ SQLite، 5 خطأ نظام ملفات (OSError).
"""
import argparse
import sqlite3
import sys

import encrypted_backup


def _parser():
    parser = argparse.ArgumentParser(description='Offline encrypted SQLite backup prototype')
    commands = parser.add_subparsers(dest='command', required=True)
    keygen = commands.add_parser('keygen', help='create a new separate key file')
    keygen.add_argument('--key', required=True)
    backup = commands.add_parser('backup', help='snapshot to a new encrypted file')
    backup.add_argument('--database', required=True)
    backup.add_argument('--output', required=True)
    backup.add_argument('--key', required=True)
    verify = commands.add_parser('verify', help='authenticate backup without writing a restore')
    verify.add_argument('--backup', required=True)
    verify.add_argument('--key', required=True)
    restore = commands.add_parser('restore', help='restore to a new plaintext SQLite file')
    restore.add_argument('--backup', required=True)
    restore.add_argument('--output', required=True)
    restore.add_argument('--key', required=True)
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.command == 'keygen':
            encrypted_backup.create_key_file(args.key)
            print('Key created; store separately and protect its recovery.')
        else:
            key = encrypted_backup.load_key_file(args.key)
            if args.command == 'backup':
                encrypted_backup.create_backup(args.database, args.output, key)
                print('Encrypted snapshot written and checked; verify recovery separately.')
            elif args.command == 'verify':
                encrypted_backup.verify_backup(args.backup, key)
                print('Backup authenticated and SQLite integrity checked; no restore written.')
            elif args.command == 'restore':
                encrypted_backup.restore_backup(args.backup, args.output, key)
                print('Restored to a new plaintext file; protect and inspect it offline.')
    except encrypted_backup.BackupError as exc:
        # رسالة BackupError ثابتة من كودنا ولا تكشف مسارات/مفاتيح.
        print(f'Backup operation failed ({exc}); no existing file was intentionally '
              'replaced. A new partial file may require manual review.', file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f'Invalid input or configuration ({exc}); nothing was written.', file=sys.stderr)
        return 3
    except sqlite3.Error:
        # نص خطأ SQLite قد يتضمن مسارات حساسة؛ نطبع وصف الفئة فقط.
        print('SQLite error; no existing file was intentionally replaced. '
              'A new partial file may require manual review.', file=sys.stderr)
        return 4
    except OSError:
        print('Filesystem error; no existing file was intentionally replaced. '
              'A new partial file may require manual review.', file=sys.stderr)
        return 5
    except Exception:
        # خطأ غير معروف: الرمز العام 1 مع الرسالة الآمنة الأصلية.
        print('Operation failed; no existing file was intentionally replaced. '
              'A new partial file may require manual review.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
