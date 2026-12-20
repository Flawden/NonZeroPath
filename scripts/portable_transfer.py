"""Local portable data commands. Run from the project directory with its Python."""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

from app.config import get_settings
from app.services.transfer_service import export_portable, import_new, verify_portable


def main(argv=None):
    parser=argparse.ArgumentParser(description='NonZeroPath portable data export / verify / import into NEW storage')
    commands=parser.add_subparsers(dest='command',required=True)
    commands.add_parser('export')
    v=commands.add_parser('verify');v.add_argument('archive',type=Path)
    i=commands.add_parser('import-new');i.add_argument('archive',type=Path);i.add_argument('--target',type=Path,required=True);i.add_argument('--confirm',required=True)
    args=parser.parse_args(argv)
    try:
        if args.command=='verify': result=verify_portable(args.archive)
        else:
            settings=get_settings();settings.validate_local_only()
            if args.command=='export':
                result={'archive':str(export_portable(settings.data_dir))}
            else:
                if args.confirm!='IMPORT-NEW':raise ValueError('Use --confirm IMPORT-NEW; existing storage is never overwritten')
                result=import_new(args.archive,args.target,settings.data_dir,settings.content_dir)
                result['new_data_dir']=str(args.target.absolute())
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    except Exception as exc:
        print(f'STOP: {type(exc).__name__}: {exc}',file=sys.stderr);return 1


if __name__=='__main__':raise SystemExit(main())
