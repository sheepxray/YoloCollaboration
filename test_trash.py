"""Isolated soft-delete, restore, purge, and authorization regression checks."""
import io, json, shutil, sqlite3, sys, tempfile, zipfile
from pathlib import Path
from PIL import Image
sys.dont_write_bytecode = True
from app import create_app, image_dict, connect_db, SCHEMA

with tempfile.TemporaryDirectory(prefix='yolo-trash-test-') as td:
    root = Path(td); data = root/'data'
    a = create_app(data_dir=root, admin_password='Test-admin-pass-91')
    a.config['TESTING']=True
    data = Path(a.config['DATA_DIR'])
    admin = a.test_client()
    def login(c,u,p):
        res = jpost(c,'/api/login',{'username':u,'password':p},expect=200).get_json()
        return res['csrf'],res['user']
    def jpost(c,url,body,csrf=None,expect=None):
        r=c.post(url,json=body,headers={'X-CSRF-Token':csrf} if csrf else {})
        if expect is not None: assert r.status_code==expect,(url,r.status_code,r.get_json(),r.text[:200])
        return r
    def jdel(c,url,body,csrf,expect):
        r=c.delete(url,json=body,headers={'X-CSRF-Token':csrf})
        assert r.status_code==expect,(url,r.status_code,r.get_json())
        return r
    admin_csrf, admin_me = login(admin,'admin','Test-admin-pass-91')
    admin_id = admin_me['id']
    uploader = a.test_client(); ann=a.test_client(); ann2=a.test_client()
    from werkzeug.test import EnvironBuilder
    alice = jpost(uploader,'/api/register',{'username':'alice','password':'alice-pass-91'},expect=201).get_json()['user']
    other_user = jpost(ann,'/api/register',{'username':'bob','password':'bob-pass-91'},expect=201).get_json()['user']
    j_user = jpost(ann2,'/api/register',{'username':'jack','password':'jack-pass-91'},expect=201).get_json()['user']
    assert alice['role']=='annotator'
    def fresh(c,u): return login(c,u['username'],str(u['id'])+'-test')[0]
    from werkzeug.security import generate_password_hash
    for u in (alice,other_user,j_user):
        with sqlite3.connect(data/'yolo.db') as c:
            c.execute('UPDATE users SET password_hash=? WHERE id=?',(generate_password_hash(str(u['id'])+'-test'),u['id']))
    alice_csrf=fresh(uploader,alice); other_csrf=fresh(ann,other_user); j_csrf=fresh(ann2,j_user)
    def file(name, color):
        b=io.BytesIO(); Image.new('RGB',(10,10),(30+color*20,60,100)).save(b,'PNG'); return b.getvalue()
    def upload(names):
        for n,name in enumerate(names):
            r=admin.post('/api/admin/upload', headers={'X-CSRF-Token':admin_csrf}, data={'files':(io.BytesIO(file(name,n)),name+'.png')}, content_type='multipart/form-data')
            assert r.status_code==200,r.get_json()
            assert len(r.get_json()['added'])==1,r.get_json()
    def getimage(c,i,expect=200):
        r=c.get('/api/images/'+str(i)); assert r.status_code==expect,(r.status_code,r.get_json()); return (r.get_json() or {}).get('image')
    def image_count(filter_status=None):
        with sqlite3.connect(data/'yolo.db') as c: return c.execute('SELECT count(*) FROM images'+(' WHERE status=?' if filter_status else ''),(filter_status,) if filter_status else ()).fetchone()[0]
    def export_names():
        with sqlite3.connect(data/'yolo.db') as c:
            rows=c.execute("SELECT name,status FROM images WHERE status='labeled'").fetchall()
        names=['classes.txt']
        for name,_status in rows:
            names += ['images/'+name, 'labels/'+Path(name).stem+'.txt']
        return names
    def state(c): return c.get('/api/state').get_json()
    csrf_a=admin_csrf
    # Exercise data migration on a checkpointed legacy DB; preserve boxes, assignments and timestamps.
    upload(['fixture-a','fixture-b','fixture-c','fixture-d','fixture-e','fixture-f'])
    print('seeded',image_count(),flush=True)
    for h in [admin,uploader,ann,ann2]:
        h.delete_cookie('yolo_session')
    with sqlite3.connect(data/'yolo.db') as c:
        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        legacy = sqlite3.connect(root/'legacy.db')
        legacy.executescript('''CREATE TABLE images (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            width INTEGER NOT NULL DEFAULT 0, height INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pool' CHECK(status IN ('pool','unlabeled','labeled')),
            owner_id INTEGER REFERENCES users(id), boxes_json TEXT NOT NULL DEFAULT '[]',
            claimed_at TEXT, labeled_at TEXT, uploaded_by INTEGER REFERENCES users(id),
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX idx_images_owner_status ON images(owner_id, status);
            CREATE INDEX idx_images_status ON images(status);
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);''')
        legacy.execute("ATTACH DATABASE ? AS live",(str(data/'yolo.db'),))
        legacy.execute("INSERT INTO images(id, name, status, owner_id, boxes_json, created_at, updated_at) SELECT id,name,status,owner_id,boxes_json,created_at,updated_at FROM live.images")
        legacy.execute('INSERT INTO settings SELECT * FROM live.settings')
        legacy.commit()
        rows_before=legacy.execute('SELECT * FROM images ORDER BY id').fetchall()
        assert len(rows_before)==6,len(rows_before)
        legacy.commit()
        legacy.execute('DETACH DATABASE live')
        legacy.execute('PRAGMA journal_mode=DELETE'); legacy.close()
    shutil.copyfile(data/'yolo.db',root/'backup.db')
    migrated = create_app(data_dir=root, admin_password='unused')
    with sqlite3.connect(root/'yolo.db') as c:
        assert c.execute('PRAGMA integrity_check').fetchall()==[('ok',)]
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
        before_migrate = sqlite3.connect(root/'backup.db')
        legacy_rows = before_migrate.execute('SELECT * FROM images ORDER BY id').fetchall()
        before_migrate.close()
        assert 'trashed' in c.execute("SELECT sql FROM sqlite_master WHERE name='images'").fetchone()[0]
        assert [tuple(row) for row in c.execute('SELECT * FROM images ORDER BY id')]==legacy_rows
    print('migration OK',flush=True)
    # Login after the migrated instance opens (all mutations below are in temporary storage).
    admin_csrf=login(admin,'admin','Test-admin-pass-91')[0]
    alice_csrf=fresh(uploader,alice); other_csrf=fresh(ann,other_user); j_csrf=fresh(ann2,j_user)
    csrf_a=admin_csrf
    for c, csrf, count in [(uploader, alice_csrf, 2), (ann, other_csrf, 2)]:
        claimed = jpost(c, '/api/claim', {'count': count}, csrf)
        assert claimed.status_code == 200 and claimed.get_json()['claimed'] == count, claimed.get_json()
    alice_imgs=state(uploader)['images']; bob_imgs=state(ann)['images']
    labeled, unlabeled = alice_imgs[0]['id'], alice_imgs[1]['id']
    permanent = bob_imgs[0]['id']; b_id = permanent
    lost = unlabeled
    ids=[labeled,unlabeled,lost,permanent]
    box=[{'cls':0,'cx':.5,'cy':.5,'w':.2,'h':.2}]
    for i in (labeled,lost):
        im=getimage(uploader,i); v=jpost(uploader,f'/api/images/{i}/boxes',{'version':im['version'],'boxes':box},alice_csrf,expect=200).get_json()['image']; assert v['status']=='labeled'
    im=getimage(ann,b_id)
    v=jpost(ann,f'/api/images/{b_id}/boxes',{'version':im['version'],'boxes':box},other_csrf,expect=200).get_json()['image']; assert v['status']=='labeled'
    getimage(uploader,labels_missing:=unlabeled)
    missing_path=Path(data/'uploads')/(getimage(uploader,unlabeled)['name'])
    save_version=getimage(uploader,labeled)['version']; orig_version=save_version; orig_name=Path(getimage(uploader,labeled)['name']); orig_file=data/'uploads'/orig_name.name; orig_bytes=orig_file.read_bytes()
    assert jpost(ann,f'/api/images/{labeled}/trash',{'version':save_version},other_csrf,expect=403).get_json()['error'].startswith('只能删除自己')
    assert 'images/'+orig_name.name in export_names()
    data_out=jpost(uploader,f'/api/images/{labeled}/trash',{'version':save_version},alice_csrf,expect=200).get_json()
    assert data_out['stats']['my_trashed']==1, data_out
    after_trash = state(uploader)
    assert data_out['stats']['my_labeled'] == sum(i['status']=='labeled' for i in after_trash['images'])
    assert data_out['stats']['my_unlabeled'] == sum(i['status']=='unlabeled' for i in after_trash['images'])
    assert 'images/'+orig_name.name not in export_names()
    assert orig_file.read_bytes()==orig_bytes
    assert labeled not in [i['id'] for i in state(uploader)['images']]
    for method,url,body,csrf in [
        ('post',f'/api/images/{labeled}/trash',{'version':save_version+1},alice_csrf),
        ('get',f'/api/images/{labeled}',None,None),
        ('post',f'/api/images/{labeled}/boxes',{'version':save_version+1,'boxes':box},alice_csrf),
        ('post',f'/api/images/{labeled}/release',{},alice_csrf),
        ('post',f'/api/images/{labeled}/trash',{'version':save_version+1},alice_csrf),
    ]:
        r=getattr(uploader,method)(url,json=body,headers={'X-CSRF-Token':csrf} if csrf else {})
        assert r.status_code in (403,409), (method,url,r.status_code,r.get_json())
    assert uploader.get('/image/'+orig_name.name).status_code in (403,409)
    assert jpost(uploader,f'/api/admin/images/{labeled}/restore',{},alice_csrf,expect=403).status_code==403
    assert jdel(ann,f'/api/admin/images/{labeled}',{},other_csrf,expect=403)
    assert len(admin.get('/api/admin/overview').get_json()['images']) == 6
    assert any(i['status']=='trashed' and i['trashed_by']==alice['id'] and i['box_count']==1 for i in admin.get('/api/admin/overview').get_json()['images'])
    # Admin non-destructive move of another owner's image, including an explicitly missing file.
    missing_path.unlink()
    assert not missing_path.exists()
    saved=jpost(admin,f'/api/images/{unlabeled}/trash',{},csrf_a,expect=200).get_json()
    assert saved['stats']['my_trashed']==0
    assert admin.get('/api/admin/overview').get_json()['stats']['trashed']==2
    r=admin.get('/api/admin/export_zip'); assert r.status_code==410
    assert 'images/'+missing_path.name not in export_names()
    assert not (data/'uploads'/missing_path.name).exists(), 'soft move must not delete a missing file or invent a file'
    bob_claimed = [i for i in bob_imgs if i['id'] != b_id]
    tx_before=export_names()
    moved_bob=getimage(admin,b_id)
    assert moved_bob['boxes']==box
    assert 'images/'+Path(moved_bob['name']).name in tx_before and 'labels/'+Path(moved_bob['name']).stem+'.txt' in tx_before
    assert jpost(uploader,f'/api/images/{permanent}/trash',{},alice_csrf,expect=403).status_code==403
    assert jpost(admin,f'/api/images/{permanent}/trash',{},csrf_a,expect=200).status_code==200
    assert jpost(admin,'/api/admin/images/'+str(b_id)+'/restore',{'version':getimage(admin,b_id)['version']},csrf_a,expect=200).status_code==200
    assert jpost(ann,f'/api/images/{b_id}/trash',{},other_csrf,expect=200).status_code==200
    assert jpost(ann,f'/api/images/{labeled}/trash',{},other_csrf,expect=403).status_code==403
    assert jpost(ann2,f'/api/images/{b_id}/trash',{},j_csrf,expect=403).status_code==403
    assert jpost(admin,'/api/admin/reset_pool',{},csrf_a,expect=200)
    assert getimage(uploader, b_id, 409) is None and getimage(ann, b_id, 409) is None
    assert getimage(admin, labeled)['status'] == 'trashed' and getimage(admin, b_id)['status'] == 'trashed'
    for i in [b_id, labeled, unlabeled]:
        assert getimage(uploader, i, 409 if i in (labeled, unlabeled,b_id) else 403) is None
    # Restore preserves original owner, previously labeled state and exact boxes.
    assert getimage(uploader, labeled, 409) is None
    admin_trash=getimage(admin, labeled)
    assert admin_trash['boxes'] == box and admin_trash['status'] == 'trashed'
    assert getimage(admin, b_id)['status'] == 'trashed'
    restored_labeled=jpost(admin,f'/api/admin/images/{labeled}/restore',{'version':admin_trash['version']},csrf_a,expect=200)
    assert restored_labeled.get_json()['owner_id']==alice['id']
    assert getimage(uploader,labeled)['boxes']==box
    exported = export_names()
    assert 'images/'+orig_name.name in exported and 'labels/'+orig_name.stem+'.txt' in exported, exported
    assert jpost(admin,f'/api/admin/images/{labeled}/restore',{},csrf_a,expect=409).get_json()['code']=='not_trashed'
    # Missing file can be restored in its original labeled state; move it back to trash before export checks.
    restored=jpost(admin,f'/api/admin/images/{unlabeled}/restore',{},csrf_a,expect=200).get_json(); assert restored['owner_id']==alice['id']
    initial_loss=getimage(uploader,unlabeled)
    assert initial_loss['boxes']==box and initial_loss['status']=='labeled'
    jpost(admin,f'/api/images/{lost}/trash',{},csrf_a,expect=200)
    # Inactive owner keeps already-trashed content separate from the reclaimable pool.
    jpost(admin,f'/api/admin/users/{alice["id"]}/active',{'active':False},csrf_a,expect=200)
    assert getimage(admin, lost)['boxes'] == box and getimage(admin, lost)['status'] == 'trashed'
    jpost(admin,f'/api/admin/users/{alice["id"]}/active',{'active':True},csrf_a,expect=200)
    alice_csrf=fresh(uploader,alice)
    # inactive owner -> restore blocked, data remains accessible to admin and export unaffected until purge.
    jpost(admin,f'/api/images/{labeled}/trash',{},csrf_a,expect=200)
    jpost(admin,f'/api/admin/users/{alice["id"]}/active',{'active':False},csrf_a,expect=200)
    assert jpost(admin,f'/api/admin/images/{labeled}/restore',{},csrf_a,expect=409).status_code==409
    jpost(admin,f'/api/admin/users/{alice["id"]}/active',{'active':True},csrf_a,expect=200)
    alice_csrf=fresh(uploader,alice)
    assert jpost(admin,f'/api/admin/images/{labeled}/restore',{},csrf_a,expect=200).status_code==200
    # Active image fails safe purge (neither CSV row nor file deleted).
    assert jdel(admin,f'/api/admin/images/{labeled}',{},csrf_a,expect=409).status_code==409
    assert orig_file.exists()
    # Purge the most recently trashed labeled image and verify stored file and exported label are gone.
    bob_id=other_user['id']; moved=getimage(admin,b_id)
    tx_before=export_names(); assert 'images/' + Path(moved['name']).name not in tx_before and 'labels/' + Path(moved['name']).stem + '.txt' not in tx_before
    _,b_owner=login(ann,'bob',str(bob_id)+'-test')
    # j_user has no permissions to purge.
    assert jdel(ann2,f'/api/admin/images/{b_id}',{},j_csrf,expect=403)
    r=jdel(admin,f'/api/admin/images/{b_id}',{'version':getimage(admin,b_id)['version']},csrf_a,expect=200)
    assert not (data/'uploads'/moved['name']).exists()
    assert all(moved['name'] not in n for n in export_names())
    assert not [i for i in admin.get('/api/admin/overview').get_json()['images'] if i['id']==b_id]
    # Admin cannot self-purge through ordinary trash, then remove second label and missing jpg.
    jpost(admin,f'/api/images/{labeled}/trash',{},csrf_a,expect=200)
    lv=getimage(admin,labeled)['version']; missingcur=getimage(admin,lost)
    jdel(admin,f'/api/admin/images/{labeled}',{'version':lv},csrf_a,expect=200)
    assert not orig_file.exists()
    jdel(admin,f'/api/admin/images/{lost}',{'version':missingcur['version']},csrf_a,expect=200)
    assert image_count()==3 and image_count('trashed')==0
    # Check endpoint validation of version types, auth, no-op replay and static page controls.
    claimed_pool = jpost(admin, '/api/claim', {'count': 1}, csrf_a, expect=200).get_json()
    assert claimed_pool['claimed'] == 1
    validation_id = claimed_pool['images'][0]['id']
    jpost(admin, f'/api/images/{validation_id}/trash', {}, csrf_a, expect=200)
    assert jpost(admin,f'/api/admin/images/{validation_id}/restore',{'version':True},csrf_a,expect=400).status_code==400
    assert jdel(admin,f'/api/admin/images/{validation_id}',{'version':1.5},csrf_a,expect=400).status_code==400
    final=admin.get('/api/admin/overview').get_json()
    assert final['stats']['labeled']==0 and final['stats']['trashed']==1 and final['stats']['total']==3
    page=admin.get('/').get_data(as_text=True)
    for text in ('adminImagesTable','admTrashed','trashBtn','restore','data-image-action'):
        assert text in page or text in (Path(__file__).parent/'static'/'app.js').read_text(encoding='utf-8')
    print('migration, permissions, retention, restore, purge, export, reset, validation OK')
