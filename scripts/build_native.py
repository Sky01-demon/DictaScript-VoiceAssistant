"""Native release entry point. Does not depend on the shell's script policy."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--toolchain', type=Path, default=os.environ.get('DICTASCRIPT_TOOLCHAIN'))
    parser.add_argument('--build-root', type=Path, default=ROOT/'build/native')
    parser.add_argument('--engine-build', type=Path, help='reuse only a matching, previously compiled snapshot')
    parser.add_argument('--jobs',type=int,choices=range(1,9),default=3)
    parser.add_argument('--online',action='store_true', help='permit Cargo to fetch locked dependencies')
    parser.add_argument('--dest',type=Path,help='optional side-by-side folder under dist (DictaScript-Native-*)')
    opts = parser.parse_args()
    if Path(sys.prefix).resolve() != ROOT/'.venv':
        parser.error('Run this script with the project .venv Python')
    work = opts.build_root.resolve()
    if not str(work).isascii() or work.is_relative_to(ROOT/'dist'):
        parser.error('Use an ASCII build directory outside dist')
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(('DICTASCRIPT_','FREE_RPA_','RPA_','DESKTOP_AGENT_','PYTHONPATH','TAURI_'))
           and not k.upper().endswith(('APIKEY','API_KEY','TOKEN','SECRET_KEY'))}
    env.update(CARGO_TARGET_DIR=str(work/'target'),PYTHONUTF8='1',PYTHONIOENCODING='utf-8')
    if opts.toolchain:
        home = opts.toolchain.resolve(strict=True)
        mingw = home/'msys2/msys64/mingw64/bin'
        env.update(CARGO_HOME=str(home/'cargo'), RUSTUP_HOME=str(home/'rustup'),
                   CC=str(mingw/'gcc.exe'), CXX=str(mingw/'g++.exe'),
                   PATH=os.pathsep.join((str(home/'cargo/bin'),str(mingw),env['PATH'])))
    cargo = str(home/'cargo/bin/cargo.exe') if opts.toolchain else 'cargo'
    def run(*args):
        subprocess.run(args,env=env,cwd=ROOT,check=True,stdin=subprocess.DEVNULL)
    engine = opts.engine_build.resolve(strict=True) if opts.engine_build else work/('engine-'+uuid.uuid4().hex)
    if not opts.engine_build:
        run(sys.executable,'-I','-B',ROOT/'scripts/build_engine.py','--work',engine,'--jobs',str(opts.jobs))
    flags = ['--manifest-path',str(ROOT/'src-tauri/Cargo.toml'),'--locked','--release','-j',str(opts.jobs)]
    if not opts.online:
        flags.append('--offline')
    run(cargo,'build',*flags,'--bin','dictascript','--bin','probe')
    run(cargo,'test',*flags,'--bin','dictascript')
    from build_engine import write_rust_receipt
    # package_native reads the receipt from the engine build directory; also
    # keep one at the build root for --engine-build inspection.
    write_rust_receipt(engine, work/'target/release')
    write_rust_receipt(work, work/'target/release')
    package = [sys.executable,'-I','-B',str(ROOT/'scripts/package_native.py'),'--work',str(engine),'--rust',str(work/'target/release')]
    if opts.dest:
        package += ['--dest',str(opts.dest)]
    run(*package)


if __name__=='__main__':
    main()
