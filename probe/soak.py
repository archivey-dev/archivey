"""Loop the RAR forward tests; log any UnRAR older than 15 s and what python does."""
import subprocess, sys, threading, time
workers, minutes = sys.argv[1], float(sys.argv[2])
PS = r"""
$now=Get-Date
$p=Get-CimInstance Win32_Process | ? { $_.Name -match 'unrar|python' }
$old=$p | ? { $_.Name -match 'unrar' -and ($now-$_.CreationDate).TotalSeconds -gt 15 }
if ($old) { foreach ($q in $p) { '{0} pid={1} ppid={2} age={3:n0}s cpu={4:n1}s handles={5} threads={6} {7}' -f $q.Name,$q.ProcessId,$q.ParentProcessId,($now-$q.CreationDate).TotalSeconds,(($q.KernelModeTime+$q.UserModeTime)/1e7),$q.HandleCount,$q.ThreadCount,$q.CommandLine }
 foreach ($q in $old) { (Get-Process -Id $q.ProcessId).Threads | % { 'unrar {0} thread {1} state={2} wait={3}' -f $q.ProcessId,$_.Id,$_.ThreadState,$_.WaitReason } } }
"""
def watch():
    while True:
        time.sleep(10)
        try:
            t = subprocess.run(["pwsh", "-NoProfile", "-Command", PS], capture_output=True, text=True, timeout=60).stdout
        except Exception as e: t = repr(e)
        if t.strip(): print(time.strftime("%H:%M:%S"), "OLD UNRAR\n" + t, flush=True)
threading.Thread(target=watch, daemon=True).start()
end = time.monotonic() + minutes * 60; n = bad = 0
while time.monotonic() < end:
    t = time.monotonic()
    rc = subprocess.run([sys.executable, "-m", "pytest", "tests/test_rar_forward.py", "-q", "--no-cov", "-n", workers, "--timeout=40", "--tb=short"]).returncode
    n += 1; bad += rc != 0
    print(f"SOAK run {n} rc={rc} {time.monotonic()-t:.0f}s bad={bad}", flush=True)
sys.exit(bad != 0)
