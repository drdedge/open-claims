"""Run a reader's recomputation script where it can reach nothing.

The script came from someone else's model, so it is untrusted. It runs in a Python built for WebAssembly, which has no
sockets and no way to start a process. It sees no environment, and its only files are that Python's own library,
read-only. Time, memory and output are capped."""
import os, pathlib, sys, tempfile, threading

HOME = pathlib.Path(os.environ.get('SANDBOX_PYTHON', '/opt/wasi-python'))     # python.wasm and lib/
SECONDS, MEMORY, OUTPUT = 10, 256 * 1024 * 1024, 2000
_built = None

def available():
    return (HOME / 'python.wasm').is_file()

def _engine():
    global _built
    if not _built:
        import wasmtime
        config = wasmtime.Config(); config.epoch_interruption = True
        engine = wasmtime.Engine(config)
        _built = engine, wasmtime.Module.from_file(engine, str(HOME / 'python.wasm'))
    return _built

def run(script, seconds=SECONDS):
    """(outcome, output). outcome is 'ran', 'error', 'too long' or 'not run'; 'ran' says only that it finished."""
    if not available(): return 'not run', 'no sandbox here'
    import wasmtime
    engine, module = _engine()
    out = bytearray()
    def keep(data):
        out.extend(bytes(data[:max(0, OUTPUT - len(out))]))
        return len(data)
    wasi = wasmtime.WasiConfig()
    wasi.argv = ['python', '-I', '-B', '-c', script]
    wasi.env = [('PYTHONHOME', '/')]
    wasi.preopen_dir(str(HOME / 'lib'), '/lib', False)
    wasi.stdout_custom = keep
    wasi.stderr_custom = keep
    store = wasmtime.Store(engine)
    store.set_wasi(wasi)
    store.set_limits(memory_size=MEMORY)
    store.set_epoch_deadline(1)
    clock = threading.Timer(seconds, engine.increment_epoch)
    linker = wasmtime.Linker(engine); linker.define_wasi()
    outcome = 'ran'
    try:
        clock.start()
        linker.instantiate(store, module).exports(store)['_start'](store)
    except wasmtime.ExitTrap as e:
        if e.code: outcome = 'error'
    except (wasmtime.Trap, wasmtime.WasmtimeError) as e:
        outcome = 'too long' if 'interrupt' in str(e) else 'error'
    finally:
        clock.cancel()
    return outcome, out.decode('utf-8', 'replace').strip()

if __name__ == '__main__':
    print(*run(sys.stdin.read()), sep='\n')
