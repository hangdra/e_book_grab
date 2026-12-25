"""Isolated metadata-only chapter coverage A/B; never opens project data or GPU."""
from contextlib import closing
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import argparse,json,sqlite3,statistics,sys,tempfile,threading,time


def main():
    a=argparse.ArgumentParser();a.add_argument('--refs',type=int,default=150000);a.add_argument('--books',type=int,default=6);a.add_argument('--rounds',type=int,default=3)
    x=a.parse_args();assert x.refs%x.books==0 and x.refs//x.books%10==0
    try:
        import psutil
        if sys.platform=='win32':psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        else:psutil.Process().nice(10)
    except (ImportError,OSError):pass
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'synthesis/src'))
    from novel_tts.services.asset_pool import AssetPool
    with tempfile.TemporaryDirectory(prefix='chapter-coverage-native-ab-') as td:
        pool=AssetPool(td);n=x.refs;per=n//x.books;size=10;unique=max(1,n//3)
        args=lambda i:(f'b{i}','cfg',24000,'opus',24000)
        # Distinct metadata/assets, no real audio or PCM. Only the columns read
        # by coverage are valid; BLOB is deliberately a one-byte test sentinel.
        with closing(sqlite3.connect(pool.db_path)) as db,db:
            db.execute('CREATE TEMP TABLE seq(i INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO seq WITH RECURSIVE nums(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM nums WHERE i+1<?) SELECT i FROM nums',(n,))
            db.execute("INSERT INTO packs SELECT printf('p%063x',i),x'00',24000,960,'opus',24000,1 FROM seq WHERE i<?",(unique,))
            db.execute("INSERT INTO assets SELECT printf('a%063x',i),printf('p%063x',i),0,960,printf('%064x',i),printf('%064x',i),printf('%064x',i) FROM seq WHERE i<?",(unique,))
            db.execute("INSERT INTO pending_chunks SELECT printf('o%063x',i/10),'g','b'||(i/?),(i%?)/1000,(i%?)/10,printf('%064x',i/10),'cfg',24000,'opus',24000 FROM seq WHERE i%10=0",(per,per,per))
            db.execute("INSERT INTO pending_parts SELECT printf('o%063x',i/10),'g',i%10,0,printf('a%063x',i%?),printf('%064x',i),printf('%064x',i+?),i%4,42,960,.1 FROM seq",(unique,n))
        print('GEOMETRY',json.dumps(dict(refs=n,books=x.books,per_book=per,chunks=n//10,assets=unique,sqlite=sqlite3.sqlite_version,db_mib=round(pool.db_path.stat().st_size/2**20,2))),flush=True)
        def timed(fn):
            # Heartbeat thread estimates worst observed scheduling delay while
            # doing Python/native work. Not a true GIL profiler or GPU measure.
            stop=threading.Event();gaps=[]
            def beat():
                last=time.perf_counter()
                while not stop.wait(.002):
                    t=time.perf_counter();gaps.append((t-last)*1000);last=t
            t=threading.Thread(target=beat,daemon=True);t.start();start=time.perf_counter();cpu=time.process_time()
            try:out=fn()
            finally:stop.set();t.join()
            return out,dict(wall_ms=round((time.perf_counter()-start)*1000,3),cpu_ms=round((time.process_time()-cpu)*1000,3),heartbeat_max_ms=round(max(gaps,default=0),3))
        old,oldfull=timed(lambda:[pool.checkpoint_coverage_snapshot(*args(i),force=True) for i in range(x.books)])
        assert sum(sum(map(len,r[1].values())) for r in old)==n
        count_tokens=[{(h['owner'],h['generation']):(h['refs'],h['soft_refs']) for h in r[0]} for r in old];del old
        prev,oldhot=timed(lambda:[pool.checkpoint_coverage_snapshot(*args(i),count_tokens[i]) for i in range(x.books)])
        assert not any(r[1] for r in prev);del prev
        cold,newfull=timed(lambda:[pool.checkpoint_coverage_exact_snapshot(*args(i)) for i in range(x.books)])
        assert sum(sum(map(len,r[1].values())) for r in cold)==n
        tokens=[{(h['owner'],h['generation']):h['coverage_token'] for h in r[0]} for r in cold]
        token_bytes=sum(len(v[-1].encode()) for d in tokens for v in d.values());del cold
        hot_rounds=[]
        for _ in range(max(1,min(5,x.rounds))):
            hot,newhot=timed(lambda:[pool.checkpoint_coverage_exact_snapshot(*args(i),tokens[i]) for i in range(x.books)])
            assert not any(r[1] for r in hot);del hot
            hot_rounds.append(newhot)
        # External equal-count replacement; legacy count query misses it.
        with closing(sqlite3.connect(pool.db_path)) as db,db:
            for i in range(x.books):db.execute("UPDATE pending_parts SET key='external'||key WHERE owner=? AND sentence=0",(f'o{i*per//10:063x}',))
        change,delta=timed(lambda:[pool.checkpoint_coverage_exact_snapshot(*args(i),tokens[i]) for i in range(x.books)])
        assert sum(len(r[1]) for r in change)==x.books and sum(sum(map(len,r[1].values())) for r in change)==x.books*10
        # Mimic six simultaneous dashboard requests and an independent WAL
        # writer. Chapter cache serializes its read snapshots with its own lock.
        tokens=[{(h['owner'],h['generation']):h['coverage_token'] for h in r[0]} for r in change];del change
        gate=threading.Lock();ready=threading.Event();stopped=threading.Event();writes=[];errors=[]
        def writer():
            with closing(sqlite3.connect(pool.db_path,timeout=3)) as db:
                ready.set()
                while not stopped.is_set():
                    start=time.perf_counter()
                    try:
                        with db:db.execute("UPDATE pending_parts SET key=key||'x' WHERE owner=? AND sentence=1",('o'+f'{0:063x}',))
                        writes.append((time.perf_counter()-start)*1000)
                    except sqlite3.Error as e:errors.append(str(e))
                    stopped.wait(.015)
        th=threading.Thread(target=writer);th.start();ready.wait()
        try:
            def request(i):
                with gate:return pool.checkpoint_coverage_exact_snapshot(*args(i),tokens[i])
            def six():
                with ThreadPoolExecutor(max_workers=x.books) as workers:return list(workers.map(request,range(x.books)))
            simultaneous,concurrent=timed(six)
            assert len(simultaneous)==x.books and not errors
        finally:stopped.set();th.join()
        print('RESULT',json.dumps(dict(old_full_metadata=oldfull,old_unchanged_count_headers=oldhot,
              exact_cold_metadata=newfull,exact_unchanged_tokens_rounds=hot_rounds,exact_unchanged_mean_wall_ms=round(statistics.mean(r["wall_ms"] for r in hot_rounds),3),exact_same_count_delta=delta,
              exact_six_serialized_concurrent=concurrent,token_mib=round(token_bytes/2**20,3),delta_generations=x.books,
              wal_writer_commits=len(writes),wal_writer_p50_ms=round(statistics.median(writes),3) if writes else None,
              wal_writer_max_ms=round(max(writes),3) if writes else None,wal_writer_errors=errors)),flush=True)

if __name__=='__main__':main()
