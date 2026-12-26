"""TEMP-only native central-pool import experiment, no production routes.

A verified private ESC1 transfer file is read-only attached to the existing
pool schema. Original BLOBs remain inside SQLite's INSERT SELECT, not Python
lists. Local asset and occurrence IDs are derived from exact local contracts.
"""
from __future__ import annotations
from contextlib import closing, contextmanager
from pathlib import Path
import fcntl
import hashlib
import os
import sqlite3
import stat
import tempfile
import time
from collections import defaultdict

from . import corpus_central_stage as stage,corpus_transfer as tr,corpus_shard_store as s
from .corpus_receive import PreparedReceive,_publish

FORMAT=stage.FORMAT
TABLES={"packs","pack_meta","assets","refs","manifest","sqlite_master","sqlite_schema"}
SCHEMA={
    "packs":stage.DDL_PACKS,"pack_meta":stage.DDL_PACK_META,"assets":stage.DDL_ASSETS,
    "refs":stage.DDL_REFS,"manifest":stage.DDL_MANIFEST}
COLS=stage.PACK_COLS
ACOLS=stage.ASSET_COLS


def require(ok,msg):
    if not ok:raise tr.TransferError(msg)


def _temp(path):
    return Path(path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())


def _stamp(path):
    st=path.lstat();require(stat.S_ISREG(st.st_mode),"ESC1拒绝非普通文件")
    return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)


def _sha_file(fd,allowed=None):
    h=hashlib.sha256();off=0
    while True:
        s._allowed(allowed);b=os.pread(fd,1024*1024,off)
        if not b:break
        off+=len(b);h.update(b)
    return h.hexdigest()


def _schema(db,alias="main",*,deep=False):
    require(alias in ("main","incoming"),"ESC1内部schema别名异常")
    for p,v in (("application_id",stage.APPLICATION_ID),("user_version",stage.USER_VERSION),
                ("page_size",stage.PAGE_SIZE),("journal_mode","delete")):
        require(db.execute(f"PRAGMA {alias}.{p}").fetchone()[0]==v,"ESC1 SQLite版本不符")
    rows=[tuple(r) for r in db.execute(f"SELECT type,name,tbl_name,sql FROM {alias}.sqlite_master ORDER BY type,name")]
    tables={r[1]:r[3] for r in rows if r[0]=="table" and r[1]==r[2]}
    require(set(tables)==set(SCHEMA) and all(s._normalize_sql(tables[k])==s._normalize_sql(v) for k,v in SCHEMA.items()),"ESC1表结构不属于白名单")
    expected={("index","sqlite_autoindex_"+t+"_1",t,None) for t in ("packs","pack_meta","assets","refs")}
    require(set(r for r in rows if r[0]!="table")==expected and len(rows)==9,"ESC1额外索引/触发器/视图")
    if deep:require([r[0] for r in db.execute(f"PRAGMA {alias}.quick_check")]==["ok"],"ESC1结构损坏")


def _src_auth(op,a,b,db,where):
    if op==sqlite3.SQLITE_SELECT:return sqlite3.SQLITE_OK
    if op==sqlite3.SQLITE_READ and a in TABLES:return sqlite3.SQLITE_OK
    if op==sqlite3.SQLITE_PRAGMA and a in {"application_id","user_version","page_size","page_count","journal_mode","quick_check"} and not b:return sqlite3.SQLITE_OK
    if op==sqlite3.SQLITE_FUNCTION and str(b or a).lower() in {"length","typeof","count","sha256"}:return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _receipt(receipt,contract):
    wanted={c["remote"]:(c["md5"],sorted(r["index"] for r in c["chunks"])) for c in contract["chapters"]}
    got={r["chapter"]:(r["md5"],sorted(r["chunks"])) for r in receipt["selected"]}
    require(receipt["protocol"]==FORMAT and (receipt["book_id"],receipt["book_md5"],receipt["revision"],receipt["variant"])==(contract["book_id"],contract["book_md5"],contract["revision"],contract["variant"]) and len(got)==len(receipt["selected"]) and got==wanted,"ESC1回执书/版本/音色/选章身份不符")
    require(receipt["pack_ids"]==sorted(set(receipt["pack_ids"])) and receipt["missing"]==sorted(set(receipt["missing"])) and set(receipt["missing"])<=set(receipt["pack_ids"]),"ESC1回执pack目录无效")
    require(0<len(receipt["pack_ids"])<=stage.MAX_PACKS,"ESC1回执包目录过大")
    for k in receipt["pack_ids"]:tr._sha(k)
    tr._sha(receipt["sha256"]);tr._sha(receipt["manifest_sha256"]);tr._sha(receipt["catalog_sha256"])
    require(type(receipt["bytes"]) is int and 0<receipt["bytes"]<=stage.MAX_BYTES and receipt["bytes"]%stage.PAGE_SIZE==0,"ESC1回执大小无效")


@contextmanager
def verified_stage(path,receipt,contract,*,trusted_key=None,allowed=None,download=None):
    """Read-only schema+file+geometry verification before any ATTACH.

    Unsigned/untrusted always takes strict file/pack SHA and quick_check.
    Only an independently authenticated sender plus the exact local
    transport's verified streamed SHA and continuous locked inode may
    avoid repeating validation of already verified immutable new bytes.
    """
    path=Path(path);require(not path.is_symlink() and _temp(path),"ESC1只接受私有系统TEMP下载文件")
    path=path.resolve();_receipt(receipt,contract);allowed0=allowed
    if trusted_key is not None:
        proof=stage.verify_receipt(receipt,trusted_key)
        require(proof["manifest_sha256"]==receipt["manifest_sha256"],"ESC1签名清单摘要不符")
    require(not any(os.path.lexists(str(path)+suffix) for suffix in ("-wal","-shm","-journal")),"ESC1拒绝旁路文件")
    attested=False;trusted=False;guard=getattr(download,"guard_fd",None)
    if guard is not None:
        from reader_app.central_stage_transport import is_verified_stage_download
        require(is_verified_stage_download(download) and Path(download.path).resolve()==path and download.receipt==receipt
                and download.sha256==receipt["sha256"] and download.bytes==receipt["bytes"],"ESC1流式回执非本机已验证文件")
        fd=os.dup(guard);attested=True;trusted=trusted_key is not None
    else:fd=os.open(path,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0))
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);stamp=_stamp(path);st=os.fstat(fd)
        require(stamp==(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns) and st.st_size==receipt["bytes"],"ESC1文件身份/尺寸变化")
        if attested:require(tuple(download.stream_identity)==stamp,"ESC1流式回执之后文件变化")
        if not trusted:require(_sha_file(fd,allowed)==receipt["sha256"] and _stamp(path)==stamp,"ESC1文件SHA变化")
        header=os.pread(fd,100,0);require(header[:16]==b"SQLite format 3\0" and header[18:20]==b"\1\1" and int.from_bytes(header[16:18],"big")==stage.PAGE_SIZE,"ESC1拒绝非独立DELETE页文件")
        uri=path.as_uri()+"?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri,uri=True,timeout=1)) as src:
            src.row_factory=sqlite3.Row;src.enable_load_extension(False);src.execute("PRAGMA trusted_schema=OFF");src.execute("PRAGMA query_only=ON")
            src.set_authorizer(_src_auth);src.create_function("sha256",1,tr.digest,deterministic=True)
            _schema(src,deep=not trusted)
            row=src.execute("SELECT doc FROM manifest LIMIT 2").fetchall()
            require(len(row)==1 and isinstance(row[0][0],bytes) and len(row[0][0])<=stage.MAX_META and tr.digest(row[0][0])==receipt["manifest_sha256"],"ESC1清单SHA/大小无效")
            doc=s._json(row[0][0])
            require(set(doc)=={"protocol","book_id","book_md5","revision","variant","chapters","missing"} and doc["protocol"]==FORMAT,"ESC1清单字段错误")
            pack_rows=src.execute("SELECT "+COLS+" FROM pack_meta LIMIT ?",(stage.MAX_PACKS+1,)).fetchall()
            packs={r["id"]:tr._pack_dict(r) for r in pack_rows};require(set(packs)==set(receipt["pack_ids"]) and len(pack_rows)==len(packs),"ESC1全包目录冲突")
            asset_rows=src.execute("SELECT "+ACOLS+" FROM assets LIMIT ?",(stage.MAX_PACKS*4+1,)).fetchall()
            assets={r["id"]:tr._asset_dict(r) for r in asset_rows};require(len(asset_rows)<=stage.MAX_PACKS*4 and len(assets)==len(asset_rows),"ESC1资产目录过大")
            # Reuse exact reference-geometry verifier without duplicating
            # audio BLOBs. Full doc reconstruction is metadata only.
            full=dict(doc,protocol=s.PROTOCOL,packs=packs,assets=assets)
            require(doc["missing"]==receipt["missing"] and stage._catalog(full)==receipt["catalog_sha256"],"ESC1预协商目录变化")
            pp,aa,chapters=s._validate_doc(full,contract,packs,set(receipt["missing"]))
            src_rows=src.execute("SELECT "+COLS+",length(blob) n,typeof(blob) type FROM packs LIMIT ?",(stage.MAX_PACKS+1,)).fetchall()
            require({r["id"] for r in src_rows}==set(receipt["missing"]) and all({k:r[k] for k in tr._PACK_FIELDS}==packs[r["id"]] and r["n"]==r["bytes"] and r["type"]=="blob" for r in src_rows),"ESC1物理缺包行不符")
            # Exact native positional rows compared to independent canonical recipe.
            expected_refs=sorted((plan["remote"],m["chunk"],i,p["asset_id"]) for plan,chunks in chapters for m in chunks for i,p in enumerate(m["pool"]["parts"]))
            actual=[tuple(r) for r in src.execute("SELECT chapter,chunk,position,asset FROM refs ORDER BY chapter,chunk,position LIMIT ?",(len(expected_refs)+1,))]
            require(actual==expected_refs,"ESC1 native refs 与权威清单位置不符")
            # SHA UDF consumes one pack at a time, outside central write lock.
            s._allowed(allowed0)
            if not trusted:require(src.execute("SELECT 1 FROM packs WHERE sha256(blob)<>id LIMIT 1").fetchone() is None,"ESC1原压缩BLOB SHA不符")
        require(_stamp(path)==stamp,"ESC1验收期间文件变化")
        yield dict(path=path,uri=uri,stamp=stamp,contract=contract,packs=packs,assets=assets,chapters=chapters,fd=fd,trusted=trusted)
        st=os.fstat(fd)
        require(_stamp(path)==stamp==(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns),"ESC1导入期间文件变化")
    finally:os.close(fd)


def _prepare_outputs(db,item,folders,write):
    remap=dict(db.execute("SELECT source,local FROM temp.asset_map"))
    out=[];loc=[];paths=set()
    contract=item["contract"]
    for plan,chunks in item["chapters"]:
        remote=plan["remote"];local=plan["local"]
        folder=Path(folders[local]).resolve()
        require(_temp(folder),"ESC1隔离位置只允许系统TEMP")
        receipts={};manifests=[]
        for source in chunks:
            m=dict(source);i=m["chunk"];stem=f"c{local:04d}-{i:03d}";path=folder/(stem+".json")
            require(path not in paths,"ESC1本机重复位置");paths.add(path)
            recipe=dict(m["pool"],parts=[dict(p,asset_id=remap[p["asset_id"]]) for p in m["pool"]["parts"]])
            owner=tr.owner_for(path);generation=tr.digest(tr.dumps([contract["book_id"],remote,contract["variant"],i,m.pop("remote_generation",None),recipe]))
            loc.append((remote,i,owner,generation))
            m.update(pool=recipe,chapter=local,remote_chapter=remote,pool_owner=owner,pool_generation=generation,portable_pool_transfer=1,
                     source_book_id=contract["book_id"],source_chapter_md5=plan["md5"],source_variant_id=contract["variant"])
            fmt=recipe["format"];ext=".opus" if fmt=="opus" else "."+fmt
            m.update(format=fmt,ext=ext[1:],bytes=int(m.get("logical_bytes") or m.get("bytes") or 0))
            manifests.append((path,m));segs=m.get("segments") or []
            receipts[i]=dict(index=i,first=m["first"],count=m["count"],duration_ms=m["duration_ms"],bytes=m["bytes"],file=stem+ext,manifest=stem+".json",sample=str(segs[0].get("text",""))[:200] if segs else "")
        out.append((local,PreparedReceive(contract["book_id"],remote,plan["md5"],contract["variant"],local,folder,write,chunks,{}, {}, {},0),(receipts,manifests)))
    db.execute("CREATE TEMP TABLE local_chunks(chapter INTEGER NOT NULL,chunk INTEGER NOT NULL,owner TEXT NOT NULL,generation TEXT NOT NULL,PRIMARY KEY(chapter,chunk),UNIQUE(owner,generation))")
    db.executemany("INSERT INTO temp.local_chunks VALUES(?,?,?,?)",loc)
    return out


def _remap(aid,pack,start,count,raw,decoded,partial):
    payload=(aid,pack,start,count,raw,decoded,partial)
    return tr.digest(tr.dumps(["imported",payload]))


def _native_commit(db,item,folders,write,allowed,*,fault=None,metrics=None,grouped=False):
    s._allowed(allowed);timing=time.perf_counter()
    def query(sql,*args):
        if grouped:
            for name in ("pack_meta","packs","assets","refs"):
                sql=sql.replace("incoming."+name,"temp.stage_"+name)
        return db.execute(sql,*args)
    equal_pack=" AND ".join("d."+k+"=m."+k for k in tr._PACK_FIELDS if k!="id")
    require(query("SELECT 1 FROM incoming.pack_meta m CROSS JOIN main.packs d ON d.id=m.id WHERE NOT ("+equal_pack+") OR length(d.blob)<>m.bytes LIMIT 1").fetchone() is None,"ESC1中央同SHA元数据冲突")
    require(query("SELECT 1 FROM incoming.packs p CROSS JOIN main.packs d ON d.id=p.id WHERE d.blob IS NOT p.blob LIMIT 1").fetchone() is None,"ESC1中央同SHA压缩字节冲突")
    # Source physically omitted known IDs: independently prove exact local
    # existing BLOB (one SHA, no Python list of BLOBs, no PCM conversion).
    require(query("SELECT 1 FROM incoming.pack_meta m LEFT JOIN incoming.packs p ON p.id=m.id LEFT JOIN main.packs d ON d.id=m.id WHERE p.id IS NULL AND (d.id IS NULL OR sha256(d.blob)<>m.id) LIMIT 1").fetchone() is None,"ESC1本地已知包缺失/损坏，需重新准备缺包")
    tr._elapsed(metrics,"native_existing_pack_checks_ms",timing);timing=time.perf_counter()
    query("""CREATE TABLE IF NOT EXISTS imported_asset_proof(
        asset TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
        pack TEXT NOT NULL,source_decoded_hash TEXT NOT NULL)""")
    p=query("""INSERT INTO main.packs(id,blob,rate,count,format,bitrate,bytes)
        SELECT p.id,p.blob,p.rate,p.count,p.format,p.bitrate,p.bytes
        FROM incoming.packs p WHERE NOT EXISTS(SELECT 1 FROM main.packs d WHERE d.id=p.id) ORDER BY p.id""").rowcount
    tr._elapsed(metrics,"native_insert_packs_ms",timing);timing=time.perf_counter()
    if fault:fault("after_packs")
    cols=tuple(k for k in tr._ASSET_FIELDS if k!="id")
    equal_asset=" AND ".join("d."+k+"=a."+k for k in cols)
    query("CREATE TEMP TABLE asset_map(source TEXT PRIMARY KEY,local TEXT NOT NULL UNIQUE)")
    query("INSERT INTO temp.asset_map SELECT a.id,CASE WHEN d.id IS NULL OR ("+equal_asset+") THEN a.id ELSE remap_id("+",".join("a."+k for k in tr._ASSET_FIELDS)+") END FROM incoming.assets a LEFT JOIN main.assets d ON d.id=a.id")
    require(query("SELECT 1 FROM temp.asset_map m CROSS JOIN incoming.assets a ON a.id=m.source CROSS JOIN main.assets d ON d.id=m.local WHERE NOT ("+equal_asset+") LIMIT 1").fetchone() is None,"ESC1本地语料ID冲突")
    query("CREATE TEMP TABLE new_assets(source TEXT PRIMARY KEY,local TEXT NOT NULL)")
    query("INSERT INTO temp.new_assets SELECT m.source,m.local FROM temp.asset_map m LEFT JOIN main.assets d ON d.id=m.local WHERE d.id IS NULL")
    n=query("INSERT INTO main.assets("+ACOLS+") SELECT m.local,"+",".join("a."+k for k in cols)+" FROM temp.new_assets m JOIN incoming.assets a ON a.id=m.source ORDER BY m.local").rowcount
    query("INSERT INTO main.imported_asset_proof SELECT m.local,a.pack,a.decoded_hash FROM temp.new_assets m JOIN incoming.assets a ON a.id=m.source ORDER BY m.local")
    tr._elapsed(metrics,"native_asset_map_and_insert_ms",timing);timing=time.perf_counter()
    outputs=_prepare_outputs(db,item,folders,write)
    tr._elapsed(metrics,"native_local_manifest_plan_ms",timing);timing=time.perf_counter()
    # Desired native rows are derived from verified refs and local owner/
    # generation + exact remap. No remote owner pathname is accepted.
    query("""CREATE TEMP TABLE wanted_refs(owner TEXT NOT NULL,generation TEXT NOT NULL,position INTEGER NOT NULL,asset TEXT NOT NULL,PRIMARY KEY(owner,generation,position)) WITHOUT ROWID""")
    query("""INSERT INTO temp.wanted_refs SELECT c.owner,c.generation,r.position,m.local
        FROM incoming.refs r JOIN temp.local_chunks c USING(chapter,chunk) JOIN temp.asset_map m ON m.source=r.asset""")
    require(query("""SELECT 1 FROM temp.local_chunks c CROSS JOIN main.refs r ON c.owner=r.owner AND c.generation=r.generation
        LEFT JOIN temp.wanted_refs w ON w.owner=r.owner AND w.generation=r.generation AND w.position=r.position AND w.asset=r.asset
        WHERE w.owner IS NULL LIMIT 1""").fetchone() is None,"ESC1本地现有句位引用冲突")
    require(query("""SELECT 1 FROM temp.wanted_refs w WHERE EXISTS(SELECT 1 FROM main.refs r WHERE r.owner=w.owner AND r.generation=w.generation)
        AND NOT EXISTS(SELECT 1 FROM main.refs r WHERE r.owner=w.owner AND r.generation=w.generation AND r.position=w.position AND r.asset=w.asset) LIMIT 1""").fetchone() is None,"ESC1本地现有句位引用不完整")
    refs=query("""INSERT INTO main.refs(owner,generation,position,asset)
        SELECT w.owner,w.generation,w.position,w.asset FROM temp.wanted_refs w
        WHERE NOT EXISTS(SELECT 1 FROM main.refs r WHERE r.owner=w.owner AND r.generation=w.generation AND r.position=w.position)
        ORDER BY w.owner,w.generation,w.position""").rowcount
    tr._elapsed(metrics,"native_refs_verify_and_insert_ms",timing)
    if fault:fault("before_commit")
    s._allowed(allowed)
    return outputs,dict(new_packs=p,new_assets=n,new_refs=refs)



def _partition(item,budget):
    if budget is None:return [(item,0)]
    require(type(budget) is int and 1<=budget<=64*1024*1024,"ESC1内部提交预算无效")
    result=[];current=[];used=set();size=0
    def finish():
        if not current:return
        by_remote={}
        for plan,m in current:
            r=plan["remote"]
            if r not in by_remote:by_remote[r]=(plan,[])
            by_remote[r][1].append(m)
        result.append((dict(item,chapters=list(by_remote.values())),size))
    for plan,chunks in item["chapters"]:
        for m in chunks:
            ids={item["assets"][p["asset_id"]]["pack"] for p in m["pool"]["parts"]}
            extra=sum(item["packs"][pk]["bytes"] for pk in ids-used)
            if current and size+extra>budget:
                finish();current=[];used=set();size=0
                extra=sum(item["packs"][pk]["bytes"] for pk in ids)
            current.append((plan,m));used.update(ids);size+=extra
    finish();return result


def _install_groups(db):
    db.execute("CREATE TEMP TABLE selected_chunks(chapter INTEGER NOT NULL,chunk INTEGER NOT NULL,PRIMARY KEY(chapter,chunk)) WITHOUT ROWID")
    db.execute("CREATE TEMP TABLE selected_assets(id TEXT PRIMARY KEY) WITHOUT ROWID")
    db.execute("CREATE TEMP TABLE selected_packs(id TEXT PRIMARY KEY) WITHOUT ROWID")
    # Local fixed views only; untrusted source schema is still strictly
    # limited to five verified native tables. Drive every join from the
    # bounded exact group, never DISTINCT on BLOB values.
    db.execute("""CREATE TEMP VIEW stage_refs AS SELECT r.* FROM selected_chunks c
        CROSS JOIN incoming.refs r ON r.chapter=c.chapter AND r.chunk=c.chunk""")
    db.execute("""CREATE TEMP VIEW stage_assets AS SELECT a.* FROM selected_assets m
        CROSS JOIN incoming.assets a ON a.id=m.id""")
    db.execute("""CREATE TEMP VIEW stage_pack_meta AS SELECT p.* FROM selected_packs m
        CROSS JOIN incoming.pack_meta p ON p.id=m.id""")
    db.execute("""CREATE TEMP VIEW stage_packs AS SELECT p.* FROM selected_packs m
        CROSS JOIN incoming.packs p ON p.id=m.id""")


def _select_group(db,item):
    for t in ("selected_chunks","selected_assets","selected_packs"):db.execute("DELETE FROM temp."+t)
    db.executemany("INSERT INTO temp.selected_chunks VALUES(?,?)",((plan["remote"],m["chunk"]) for plan,chunks in item["chapters"] for m in chunks))
    db.execute("INSERT INTO temp.selected_assets SELECT DISTINCT r.asset FROM temp.stage_refs r")
    db.execute("INSERT INTO temp.selected_packs SELECT DISTINCT a.pack FROM temp.stage_assets a")


def _drop_group(db):
    for name in ("wanted_refs","local_chunks","new_assets","asset_map"):
        db.execute("DROP TABLE IF EXISTS temp."+name)

def _drop_selection(db):
    for name in ("stage_refs","stage_assets","stage_pack_meta","stage_packs"):
        db.execute("DROP VIEW IF EXISTS temp."+name)
    for name in ("selected_chunks","selected_assets","selected_packs"):
        db.execute("DROP TABLE IF EXISTS temp."+name)

def receive_file(pool,path,receipt,contract,folders,write,*,trusted_key=None,allowed=None,metrics=None,fault=None,download=None,writer=None,group_bytes=None):
    """Existing central DB only, exact private source and destination TEMP."""
    root=Path(pool.root).resolve();require(_temp(root) and _temp(Path(pool.db_path)),"ESC1实验仅允许系统TEMP目的语料池")
    before=time.perf_counter()
    with verified_stage(path,receipt,contract,trusted_key=trusted_key,allowed=allowed,download=download) as item:
        tr._elapsed(metrics,"stage_verify_wall_ms",before)
        if metrics is not None:metrics["stage_verified_stream"]=metrics.get("stage_verified_stream",0)+int(item["trusted"])
        own=writer is None
        db=sqlite3.connect(Path(pool.db_path).resolve().as_uri()+"?mode=rw",uri=True,timeout=120,isolation_level=None) if own else writer._connection(pool)
        db.row_factory=sqlite3.Row;db.enable_load_extension(False);db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON");db.execute("PRAGMA synchronous=FULL")
        if own:
            db.execute("PRAGMA cache_size=-65536");db.execute("PRAGMA wal_autocheckpoint=8192")
        else:writer._guard_wal(db,metrics)
        db.create_function("sha256",1,tr.digest,deterministic=True)
        db.create_function("remap_id",7,_remap,deterministic=True)
        attached=False
        try:
            s._allowed(allowed);require(_stamp(item["path"])==item["stamp"],"ESC1准备ATTACH时文件变化")
            db.execute("ATTACH DATABASE ? AS incoming",(item["uri"],));attached=True
            _schema(db,"incoming")
            # Fixed SQL ONLY. Main is trusted existing local schema, incoming
            # schema verified twice; forbid any write, attach or external
            # query in incoming regardless of future SQL changes.
            def guard(op,a,b,name,trigger):
                if name=="incoming" and op not in (sqlite3.SQLITE_READ,sqlite3.SQLITE_SELECT,sqlite3.SQLITE_FUNCTION):return sqlite3.SQLITE_DENY
                if op in (sqlite3.SQLITE_ATTACH,sqlite3.SQLITE_DETACH):return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            grouped=group_bytes is not None;groups=_partition(item,group_bytes)
            if grouped:_install_groups(db)
            db.set_authorizer(guard)
            merged={};total=dict(new_packs=0,new_assets=0,new_refs=0)
            try:
                for unit,group_size in groups:
                    s._allowed(allowed)
                    if grouped:
                        _select_group(db,unit)
                        if db.in_transaction:db.commit()  # TEMP selection only, persistent writer implicit transaction
                    if writer is not None and grouped:writer._guard_wal(db,metrics)
                    t=time.perf_counter();db.execute("BEGIN IMMEDIATE");tr._elapsed(metrics,"persist_sql_begin_wall_ms",t)
                    try:
                        t=time.perf_counter();results,counts=_native_commit(db,unit,folders,write,allowed,fault=fault,metrics=metrics,grouped=grouped)
                        tr._elapsed(metrics,"persist_sql_work_wall_ms",t)
                        require(_stamp(item["path"])==item["stamp"],"ESC1提交前源文件变化")
                        t=time.perf_counter();db.commit();tr._elapsed(metrics,"persist_sql_commit_wall_ms",t)
                    except BaseException:db.rollback();raise
                    # FULL proof precedes each individual durable publication.
                    if fault:fault("after_commit")
                    for local,prepared,result in results:merged.setdefault(local,{}).update(_publish(pool,prepared,result,metrics))
                    for k,v in counts.items():total[k]+=v
                    if metrics is not None:
                        metrics["native_group_count"]=metrics.get("native_group_count",0)+1
                        metrics["native_group_max_bytes"]=max(metrics.get("native_group_max_bytes",0),group_size)
                    _drop_group(db)
            except BaseException as error:
                if merged:raise tr.ReceivePartialError([(ch,rows) for ch,rows in sorted(merged.items())],[error]) from error
                raise
            finally:db.set_authorizer(None)
            if grouped:_drop_selection(db)
            db.execute("DETACH DATABASE incoming");attached=False
            return [(ch,rows) for ch,rows in sorted(merged.items())],total
        finally:
            db.set_authorizer(None)
            if db.in_transaction:db.rollback()
            # These transient tables are fixed names owned by this receiver.
            _drop_group(db)
            _drop_selection(db)
            if attached:db.execute("DETACH DATABASE incoming")
            if own:db.close()
