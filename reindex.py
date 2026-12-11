#!/usr/bin/env python3
"""Build or refresh Huddle's semantic search index.

    python reindex.py            # index anything new or changed
    python reindex.py --force    # re-embed every meeting
    python reindex.py --status   # show what is indexed

Uses the local bge-small-en-v1.5 model. No transcript text leaves the machine.
"""
import argparse
import sys
import time

import database as store
import retrieval


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="re-embed every meeting")
    parser.add_argument("--status", action="store_true", help="print index status")
    args = parser.parse_args()

    store.init()
    if args.status:
        info = retrieval.status()
        print(f"model:   {info['model']}")
        print(f"chunks:  {info['chunks']}")
        print(f"updated: {info['updated'] or 'never'}")
        return 0

    started = time.time()

    def progress(mid, chunks):
        print(f"  meeting {mid}: {chunks} passages", flush=True)

    result = retrieval.reindex_all(force=args.force, progress=progress)
    print(f"indexed {result['chunks']} passages across {result['meetings']} meetings "
          f"in {time.time() - started:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
