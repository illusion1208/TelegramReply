import {createServer} from 'node:http';
import {DatabaseSync} from 'node:sqlite';
import {mkdirSync, existsSync, readFileSync, writeFileSync, renameSync, chmodSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {createHash, randomUUID} from 'node:crypto';
import {Zalo, ThreadType, SyncDeviceStatus, SyncMessageStatus, LoginQRCallbackEventType as QR} from 'zca-js';

const fail = (status, message) => Object.assign(new Error(message), {status});
const wireId = x => typeof x === 'string' ? x : Number.isSafeInteger(x) ? String(x) : '';
const confirmedRecall = '[Tin nhắn đã thu hồi]';
const legacyRecall = '[Chưa xác minh được trạng thái tin nhắn]';
const cleanName = x => typeof x === 'string' && x.trim() !== 'Người dùng Zalo' ? x.trim().slice(0,150) : '';
function safeMedia(kind, value) {
  if (!['image','sticker'].includes(kind) || typeof value !== 'string' || value.length>4096 || /[\x00-\x20]/.test(value)) return null;
  try {
    const u = new URL(value);
    if (u.protocol !== 'https:' || u.username || u.password || (u.port && u.port !== '443') ||
        !(u.hostname === 'zalo-api.zadn.vn' || ['zdn.vn','zaloapp.com'].some(host=>u.hostname === host || u.hostname.endsWith('.'+host)))) return null;
    return {kind,url:u.href};
  } catch { return null; }
}
const validId = x => typeof x === 'string' && x.length > 0 && x.length <= 150;
export function createBridge({dataDir, zaloFactory = () => new Zalo({selfListen:true, checkUpdate:false, logging:false}), retryDelayMs=5000}) {
  mkdirSync(dataDir, {recursive:true, mode:0o700});
  const dbPath = join(dataDir, 'bridge.sqlite');
  const db = new DatabaseSync(dbPath);
  chmodSync(dbPath, 0o600);
  db.exec(`PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY,name TEXT);
    CREATE TABLE IF NOT EXISTS messages(chat_id TEXT,id TEXT,out INTEGER,text TEXT,is_text INTEGER,ts INTEGER,PRIMARY KEY(chat_id,id));
    CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,body TEXT);
    CREATE TABLE IF NOT EXISTS revoked(chat_id TEXT,id TEXT,PRIMARY KEY(chat_id,id));
    CREATE TABLE IF NOT EXISTS unverified_revokes(chat_id TEXT,id TEXT,PRIMARY KEY(chat_id,id));
    CREATE TABLE IF NOT EXISTS sends(request_id TEXT PRIMARY KEY,chat_id TEXT,digest TEXT,message_id TEXT);`);
  if (!db.prepare('PRAGMA table_info(messages)').all().some(row=>row.name==='media')) db.exec("ALTER TABLE messages ADD COLUMN media TEXT NOT NULL DEFAULT ''");
  // The old bridge recorded exact and whole-chat recalls identically.
  if (!db.prepare("SELECT 1 FROM meta WHERE key='recall_labels_v2'").get()) {
    db.exec('BEGIN IMMEDIATE');
    try {
      db.exec('INSERT INTO unverified_revokes SELECT chat_id,id FROM revoked');
      db.prepare(`INSERT INTO events(body)
        SELECT json_object('chat_id',m.chat_id,'message',json_object(
          'id',m.id,'out',json(CASE WHEN m.out THEN 'true' ELSE 'false' END),
          'text',?,'is_text',json('false'),'media',NULL,'timestamp_ms',m.ts,'source','history'))
        FROM messages m JOIN unverified_revokes u ON u.chat_id=m.chat_id AND u.id=m.id`).run(legacyRecall);
      db.prepare(`UPDATE messages SET text=?,is_text=0,media=''
        WHERE (chat_id,id) IN (SELECT chat_id,id FROM unverified_revokes)`).run(legacyRecall);
      db.exec("INSERT INTO meta VALUES ('recall_labels_v2','1'); COMMIT");
    } catch (error) {
      db.exec('ROLLBACK');
      throw error;
    }
  }
  const getOwner = () => db.prepare("SELECT value FROM meta WHERE key='owner'").get()?.value || '';
  let api = null, pending = null, closed = false, historyTimer=null, historyCursor='', historyPages=0;
  let state = {connected:false,status:'idle',error:'',account:db.prepare("SELECT value FROM meta WHERE key='account'").get()?.value || '',qr_image:'', connection_id:0,last_close_code:null,history_status:'idle',history_received:0,history_batches:0,history_skipped:0};
  let phoneSync = null, syncReady = false;
  state.phone_sync = {status:'idle'};
  const credentialsPath = join(dataDir, 'credentials.json');
  let retryTimer = null, retryCount = 0;
  function retrySavedSession() {
    state.status='reconnecting';state.error='';
    if (closed || retryTimer) return;
    const delay = Math.min(300000, retryDelayMs * 2 ** Math.min(retryCount++, 16));
    retryTimer = setTimeout(() => {retryTimer=null;login(true);}, delay);
    retryTimer.unref();
  }
  let nameTimer = null, nameLookup = null;
  function resolveMissingNames(delay=100) {
    if (closed || nameTimer || nameLookup || !state.connected || typeof api?.getUserInfo !== 'function') return;
    const ids = db.prepare("SELECT id FROM chats WHERE name IS NULL OR TRIM(name) IN ('','Người dùng Zalo') LIMIT 20").all().map(row=>row.id);
    if (!ids.length) return;
    const candidate = api;
    nameTimer = setTimeout(() => {
      nameTimer = null;
      if (closed || api !== candidate || !state.connected) return;
      let retry = 60000;
      nameLookup = (async () => {
        try {
          const info = await candidate.getUserInfo(ids);
          if (closed || api !== candidate || !state.connected) return;
          for (const id of ids) {
            const profile = info?.changed_profiles?.[id] || info?.changed_profiles?.[id + '_0'];
            if (!profile || (profile.userId && wireId(profile.userId) !== id)) continue;
            const name = cleanName(profile.displayName) || cleanName(profile.zaloName);
            if (name) db.prepare("UPDATE chats SET name=? WHERE id=? AND (name IS NULL OR TRIM(name) IN ('','Người dùng Zalo'))").run(name,id);
          }
        } catch { retry = 300000; }
        finally { nameLookup = null; if (!closed) resolveMissingNames(retry); }
      })();
    }, delay);
    nameTimer.unref();
  }
  const stickerQueue = new Map(), stickerCache = new Map();
  let stickerBusy = false;
  function resolveSticker(id, chat, message) {
    if (closed || !Number.isSafeInteger(id) || id<=0 || typeof api?.getStickersDetail !== 'function') return;
    const cached = stickerCache.get(id);
    if (cached) {store(chat,{...message,media:cached,source:'history'});return;}
    if (stickerQueue.size>=200) return;
    const targets = stickerQueue.get(id) || [];
    if (targets.length<100 && !targets.some(item=>item.chat===chat && item.message.id===message.id)) targets.push({chat,message});
    stickerQueue.set(id,targets);
    if (!stickerBusy) void drainStickers();
  }
  async function drainStickers() {
    stickerBusy = true;
    try {
      while (!closed && state.connected && stickerQueue.size) {
        const [id,targets] = stickerQueue.entries().next().value, candidate = api;
        try {
          const result = await candidate.getStickersDetail(id);
          if (closed || candidate !== api || !state.connected) break;
          const sticker = Array.isArray(result) && result.find(item=>Number(item.id)===id);
          const media = safeMedia('sticker',sticker?.stickerWebpUrl) || safeMedia('sticker',sticker?.stickerUrl);
          if (media) {
            if (stickerCache.size>=256) stickerCache.delete(stickerCache.keys().next().value);
            stickerCache.set(id,media);
            for (const target of targets) store(target.chat,{...target.message,media,source:'history'});
          }
        } catch { /* A missing sticker must not interrupt message synchronization. */ }
        stickerQueue.delete(id);
      }
    } finally {stickerBusy=false;}
  }
  const latest = chat => db.prepare('SELECT id FROM messages WHERE chat_id=? ORDER BY COALESCE(ts,0) DESC,rowid DESC LIMIT 1').get(chat)?.id || '';
  function store(chat, message, name='') {
    if (!validId(chat) || !validId(message.id)) return;
    message = {...message,media:safeMedia(message.media?.kind,message.media?.url)};
    name = cleanName(name);
    if (name) db.prepare('UPDATE chats SET name=? WHERE id=?').run(name,chat);
    if (db.prepare('SELECT 1 FROM revoked WHERE chat_id=? AND id=?').get(chat,message.id)) {
      const unverified = db.prepare('SELECT 1 FROM unverified_revokes WHERE chat_id=? AND id=?').get(chat,message.id);
      message = {...message,text:unverified ? legacyRecall : confirmedRecall,is_text:false,media:null};
    }
    const prior = db.prepare('SELECT * FROM messages WHERE chat_id=? AND id=?').get(chat, message.id);
    const media = message.media ? JSON.stringify(message.media) : '';
    if (prior && prior.text === message.text && !!prior.is_text === message.is_text && prior.media === media) {resolveMissingNames();return;}
    db.exec('BEGIN IMMEDIATE');
    try {
      db.prepare('INSERT OR IGNORE INTO chats VALUES (?,?)').run(chat, name || 'Người dùng Zalo');
      if (name) db.prepare('UPDATE chats SET name=? WHERE id=?').run(name.slice(0,150),chat);
      db.prepare('INSERT INTO messages(chat_id,id,out,text,is_text,ts,media) VALUES (?,?,?,?,?,?,?) ON CONFLICT(chat_id,id) DO UPDATE SET text=excluded.text,is_text=excluded.is_text,media=excluded.media')
        .run(chat,message.id,Number(message.out),message.text,Number(message.is_text),message.timestamp_ms,media);
      db.prepare('INSERT INTO events(body) VALUES (?)').run(JSON.stringify({chat_id:chat,message}));
      db.exec('COMMIT');
    } catch (e) {db.exec('ROLLBACK'); throw e;}
    resolveMissingNames();
  }
  function receive(m, source) {
    if (m.type !== ThreadType.User || typeof m.isSelf !== 'boolean') return;
    const d = m.data || {};
    const thread=wireId(m.threadId), id=wireId(d.msgId);
    if (!validId(thread) || !validId(id)) {if(source==='history')state.history_skipped++;return;}
    const ts = Number(d.ts);
    const isText = typeof d.content === 'string' && (!d.msgType || d.msgType === 'webchat');
    const content = d.content && typeof d.content === 'object' ? d.content : {};
    const kind = d.msgType==='chat.photo' ? 'image' : d.msgType==='chat.sticker' ? 'sticker' : '';
    const media = [content.href,content.normalUrl,content.hdUrl,content.stickerWebpUrl,content.stickerUrl,content.thumb,content.thumbUrl]
      .map(value=>safeMedia(kind,value)).find(Boolean) || null;
    const label = kind==='image' ? '[Ảnh]' : kind==='sticker' ? '[Sticker]' : d.msgType==='chat.voice' ? '[Tin nhắn thoại]' : '[Nội dung chưa hỗ trợ]';
    const message = {id,client_id:typeof d.cliMsgId === 'string' ? d.cliMsgId : '',out:m.isSelf,
      text:isText ? d.content.slice(0,8000) : label,is_text:isText,media,
      timestamp_ms:Number.isFinite(ts) && ts >= 946684800000 && ts <= Date.now()+300000 ? ts : null,source};
    store(thread,message,!m.isSelf && typeof d.dName === 'string' ? d.dName : '');
    if (kind==='sticker' && !media) resolveSticker(Number(content.id || content.stickerId || content.sticker_id),thread,message);
  }
  function startPhoneSync({days=7}) {
    if (![7,30,90].includes(days)) throw fail(400,'Chỉ chọn 7, 30 hoặc 90 ngày');
    if (phoneSync) return {ok:true};
    if (!state.connected || !syncReady || typeof api?.syncMessages !== 'function') throw fail(503,'Phiên Zalo chưa sẵn sàng đồng bộ.');
    const candidate=api, connection=state.connection_id, owner=getOwner();
    const current=()=>!closed && state.connected && api===candidate && state.connection_id===connection;
    const report=state.phone_sync={status:'waiting_phone',days,chats:0,added:0,received:0,
      checked_chats:0,total_chats:0,skipped:0,groups:0,errors:0};
    const cutoff=Date.now()-days*24*60*60*1000;
    const alreadyStored=db.prepare('SELECT 1 FROM messages WHERE chat_id=? AND id=?');
    const rememberChat=db.prepare('INSERT OR IGNORE INTO chats VALUES (?,?)');
    phoneSync = (async () => {
      try {
        const data=await candidate.syncMessages({
          from:cutoff,deviceName:'Reply sv222',
          onProgress(progress) {
            if (!current()) return;
            if (progress.type==='device_status' && progress.status===SyncDeviceStatus.WaitingConfirm) report.status='confirm';
            else if (progress.type==='device_status' && progress.status===SyncDeviceStatus.Idle) report.status='waiting_phone';
            else report.status='receiving';
            if (progress.type==='conversations') report.total_chats=progress.total;
            if (progress.type==='messages') {
              report.checked_chats=progress.conversations;
              report.total_chats=progress.totalConversations;
              report.received=progress.messages;
            }
          }
        });
        if (!current()) return;
        report.status='importing';
        let processed=0;
        for (const thread of data.conversations) {
          if (thread.type===ThreadType.Group) {report.groups++;continue;}
          if (thread.type!==ThreadType.User || !validId(thread.threadId) || thread.threadId===owner) continue;
          const chat=thread.threadId;
          rememberChat.run(chat,'Người dùng Zalo');
          report.chats++;
          for (const m of thread.messages) {
            if (++processed % 200 === 0) {
              await new Promise(resolve => setImmediate(resolve));
              if (!current()) return;
            }
            // Only import resolved messages with stable IDs; the same IDs arrive on the live socket.
            if (!/^[1-9][0-9]{0,19}$/.test(m.msgId ?? '') || typeof m.msgId!=='string' ||
                (m.uidFrom!==owner && m.uidFrom!==chat) ||
                ![SyncMessageStatus.Sent,SyncMessageStatus.Received,SyncMessageStatus.Seen].includes(m.status) ||
                !Number.isSafeInteger(m.ts) || m.ts<cutoff || m.ts>Date.now()+300000 ||
                m.msgType!==1 || typeof m.content!=='string' || !m.content.trim()) {report.skipped++;continue;}
            // Keep any existing live record, including a tombstone, even if the phone returns older content.
            if (alreadyStored.get(chat,m.msgId)) continue;
            store(chat,{id:m.msgId,out:m.uidFrom===owner,text:m.content.slice(0,8000),is_text:true,timestamp_ms:m.ts,source:'history'});
            report.added++;
          }
        }
        report.errors=data.errors.length;
        report.status='complete';
        resolveMissingNames();
      } catch (err) {
        if (current()) {
          const error=String(err?.message || '');
          report.status=/rejected on the phone|cancelled on the phone/i.test(error) ? 'declined'
            : /did not answer|did not come back|not confirmed|stopped sending|timed out/i.test(error) ? 'timeout'
            : 'error';
        }
      } finally {
        if (!current()) report.status='disconnected';
      }
    })().finally(()=>{phoneSync=null;});
    return {ok:true};
  }
  async function attach(candidate, credentials) {
    if (closed) return;
    const uid = candidate.getOwnId();
    if (!validId(uid) || (getOwner() && getOwner() !== uid)) {
      candidate.listener.stop();
      throw fail(409,'Tài khoản khác chủ dữ liệu đã lưu; chưa kết nối để tránh trộn tin.');
    }
    db.prepare("INSERT OR IGNORE INTO meta VALUES ('owner',?)").run(uid);
    let name = state.account || 'Zalo';
    try {const info = await candidate.fetchAccountInfo(); name = info.profile?.displayName || info.profile?.zaloName || name;} catch {}
    if (closed) return;
    state.account = String(name).slice(0,150);
    db.prepare("INSERT INTO meta VALUES ('account',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").run(state.account);
    if (credentials) {
      writeFileSync(credentialsPath+'.tmp',JSON.stringify(credentials),{mode:0o600});
      renameSync(credentialsPath+'.tmp',credentialsPath); chmodSync(credentialsPath,0o600);
    }
    api = candidate;
    const current = () => !closed && api === candidate;
    candidate.listener.on('message', m => {if(current() && state.connected) receive(m,'live');});
    function requestHistory(cursor=null) {
      clearTimeout(historyTimer);state.history_status='requesting';
      historyTimer=setTimeout(()=>{state.history_status='timeout';},20000);
      historyTimer.unref();
      try {candidate.listener.requestOldMessages(ThreadType.User,cursor);} catch {clearTimeout(historyTimer);state.history_status='error';}
    }
    candidate.listener.on('cipher_key', () => {
      if(!current() || !state.connected) return;
      syncReady=true;retryCount=0;
      historyCursor='';historyPages=0;state.history_received=0;state.history_batches=0;state.history_skipped=0;
      requestHistory();
    });
    candidate.listener.on('old_messages', (messages,type) => {
      if(!current() || !state.connected || type !== ThreadType.User || !Array.isArray(messages)) return;
      clearTimeout(historyTimer);historyPages++;state.history_batches++;state.history_received+=messages.length;
      for(const m of messages) receive(m,'history');
      const ids=messages.map(m=>wireId(m.data?.msgId)).filter(id=>/^\d+$/.test(id));
      const oldest=ids.reduce((a,b)=>!a || BigInt(b)<BigInt(a) ? b : a,'');
      if(oldest && oldest!==historyCursor && historyPages<30) {historyCursor=oldest;requestHistory(oldest);}
      else state.history_status=state.history_received ? 'complete' : 'empty';
    });
    candidate.listener.on('undo', m => {
      if (!current() || !state.connected || m.isGroup) return;
      const chat = wireId(m.threadId);
      const id = wireId(m.data?.content?.globalMsgId);
      if (!validId(chat) || !/^[1-9][0-9]{0,19}$/.test(id)) return;
      db.prepare('INSERT OR IGNORE INTO revoked VALUES (?,?)').run(chat,id);
      db.prepare('DELETE FROM unverified_revokes WHERE chat_id=? AND id=?').run(chat,id);
      const old = db.prepare('SELECT out,ts FROM messages WHERE chat_id=? AND id=?').get(chat,id);
      if (old) store(chat,{id,out:!!old.out,text:confirmedRecall,is_text:false,timestamp_ms:old.ts,source:'recall'});
    });
    candidate.listener.on('connected', () => {
      if(!current()) return;
      clearTimeout(retryTimer);retryTimer=null;
      syncReady=false;state.connection_id=randomUUID(); state.connected=true; state.status='connected'; state.last_close_code=null; state.error=''; state.qr_image='';
      state.history_status='waiting_key';
      resolveMissingNames();
    });
    candidate.listener.on('disconnected', code => {
      if(!current()) return;
      syncReady=false;clearTimeout(historyTimer);state.connected=false;state.status='reconnecting';state.qr_image='';state.error='';
      state.last_close_code=Number.isInteger(code) ? code : null;
      console.info('Zalo socket closed:',state.last_close_code);
    });
    candidate.listener.on('closed', code => {
      if(!current()) return;
      if(code===3000) {state.status='disconnected';state.error='Zalo đóng kết nối trùng phiên (3000). Đóng phiên Zalo Web khác rồi bấm kết nối lại.';}
      else if(code===3003) {state.status='auth_required';state.error='Zalo đã thu hồi phiên (3003). Tạo QR mới để đăng nhập.';}
      else if(existsSync(credentialsPath)) retrySavedSession();
      else state.status='auth_required';
    });
    candidate.listener.on('error',()=>{}); // Socket failures also emit disconnected; decoding errors can leave the socket open.
    // The SDK may retry or rotate endpoints before emitting the terminal closed event.
    candidate.listener.start({retryOnClose:true});
  }
  function login(restore=false) {
    if(closed || pending || state.connected || state.status==='connecting') return;
    clearTimeout(retryTimer);retryTimer=null;
    if(restore && !existsSync(credentialsPath)) {state.status='auth_required';return;}
    if(!restore) retryCount=0;
    state.status=restore ? 'reconnecting' : 'connecting';state.error='';state.qr_image='';
    pending = (async () => {
      const client = zaloFactory();
      const previous=api;api=null;previous?.listener.stop();
      if(restore) {
        let saved;
        try {saved=JSON.parse(readFileSync(credentialsPath,'utf8'));} catch(e) {
          if(e instanceof SyntaxError || e.code==='ENOENT') throw fail(401,'Phiên đã lưu không còn dùng được');
          throw e;
        }
        if(!saved?.imei || !saved.cookie || !saved.userAgent) throw fail(401,'Phiên đã lưu không còn dùng được');
        await attach(await client.login(saved));
      } else {
        let credentials;
        const candidate = await client.loginQR({}, event => {
          if(closed) {event.actions?.abort?.(); return;}
          if(event.type === QR.QRCodeGenerated) {state.status='qr'; state.qr_image='data:image/png;base64,'+event.data.image;}
          else if(event.type === QR.QRCodeScanned) {state.status='waiting_confirmation';state.qr_image='';}
          else if(event.type === QR.QRCodeExpired || event.type === QR.QRCodeDeclined) {
            state.status=event.type === QR.QRCodeExpired ? 'expired' : 'declined';state.qr_image='';event.actions?.abort?.();
          } else if(event.type === QR.GotLoginInfo) credentials=event.data;
        });
        await attach(candidate,credentials);
      }
    })().catch(e => {
      if(closed || ['expired','declined'].includes(state.status)) return;
      state.connected=false;state.qr_image='';
      const denied = [401,403].includes(e.status) || ['Đăng nhập thất bại','Missing required params',
        'Failed to fetch login info: Unauthorized','Failed to fetch login info: Forbidden'].includes(e.message);
      if(restore && !denied && e.status!==409) retrySavedSession();
      else {
        state.status=restore && denied ? 'auth_required' : 'error';
        state.error=e.status===409 ? e.message : 'Chưa đăng nhập được Zalo. Bấm tạo QR mới và xác nhận trên điện thoại.';
      }
    })
      .finally(() => {pending=null;});
  }
  async function send(body) {
    const {chat_id:chat,text,request_id:key,expected_last_id:expected} = body;
    if(!validId(chat) || typeof text !== 'string' || !text.trim() || text.length>2000 ||
       typeof key !== 'string' || !/^[0-9a-f-]{36}$/i.test(key) || typeof expected !== 'string') throw fail(400,'Yêu cầu không hợp lệ');
    const digest = createHash('sha256').update(text).digest('hex');
    const prior = db.prepare('SELECT * FROM sends WHERE request_id=?').get(key);
    if(prior) {
      if(prior.chat_id !== chat || prior.digest !== digest) throw fail(409,'Mã gửi đã được dùng');
      if(!prior.message_id) throw fail(409,'Chưa xác định kết quả lần gửi trước; không tự gửi lại');
      return {ok:true,message_id:prior.message_id};
    }
    if(body.expected_connection_id !== state.connection_id) throw Object.assign(fail(409,'Phiên kết nối đã thay đổi'),{not_sent:true});
    if(!state.connected || !api) throw Object.assign(fail(503,'Zalo chưa kết nối'),{not_sent:true});
    if(!db.prepare('SELECT 1 FROM chats WHERE id=?').get(chat) || latest(chat)!==expected) throw Object.assign(fail(409,'Hội thoại đã thay đổi'),{not_sent:true});
    if(db.prepare('SELECT 1 FROM sends WHERE chat_id=? AND message_id IS NULL').get(chat)) throw fail(409,'Lần gửi trước chưa rõ kết quả');
    db.prepare('INSERT INTO sends VALUES (?,?,?,NULL)').run(key,chat,digest);
    try {
      const result = await api.sendMessage(text,chat,ThreadType.User);
      const id = wireId(result?.message?.msgId);
      if(!validId(id)) throw new Error('No receipt');
      db.prepare('UPDATE sends SET message_id=? WHERE request_id=?').run(id,key);
      store(chat,{id,out:true,text,is_text:true,timestamp_ms:Date.now(),source:'live'});
      return {ok:true,message_id:id};
    } catch {throw fail(502,'Chưa xác định Zalo đã nhận tin; không tự gửi lại');}
  }
  const server = createServer(async (req,res) => {
    res.setHeader('Content-Type','application/json; charset=utf-8');res.setHeader('Cache-Control','no-store');
    try {
      const url = new URL(req.url,'http://bridge');let result;
      if(req.method==='GET' && url.pathname==='/health') result={ok:true};
      else if(req.method==='GET' && url.pathname==='/state') result={...state,phone_sync_ready:syncReady && typeof api?.syncMessages==='function',owner_uid:getOwner(),chats:db.prepare('SELECT * FROM chats ORDER BY rowid DESC').all(),cursor:db.prepare('SELECT MAX(seq) AS seq FROM events').get().seq || 0};
      else if(req.method==='GET' && url.pathname==='/events') {
        const after=Number(url.searchParams.get('after') || 0), limit=Math.min(200,Number(url.searchParams.get('limit') || 200));
        if(!Number.isSafeInteger(after)||after<0||!Number.isSafeInteger(limit)||limit<1) throw fail(400,'Cursor không hợp lệ');
        const rows=db.prepare('SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?').all(after,limit+1);
        result={events:rows.slice(0,limit).map(r=>({seq:r.seq,...JSON.parse(r.body)})),more:rows.length>limit};
      } else if(req.method==='POST' && ['/login','/send','/sync-phone'].includes(url.pathname)) {
        let size=0, chunks=[];
        for await(const chunk of req) {size+=chunk.length;if(size>16384) throw fail(413,'Yêu cầu quá dài');chunks.push(chunk);}
        let body;try {body=JSON.parse(Buffer.concat(chunks).toString()||'{}');} catch {throw fail(400,'JSON không hợp lệ');}
        if(!body || typeof body!=='object' || Array.isArray(body)) throw fail(400,'Yêu cầu không hợp lệ');
        if(url.pathname==='/login') {if(state.status!=='reconnecting') login(state.status==='disconnected');result={ok:true};}
        else if(url.pathname==='/sync-phone') result=startPhoneSync(body);
        else result=await send(body);
      } else throw fail(404,'Không có đường dẫn');
      res.end(JSON.stringify(result));
    } catch(e) {res.statusCode=e.status || 500;res.end(JSON.stringify({error:e.status ? e.message : 'Lỗi API Zalo nội bộ',not_sent:e.not_sent===true}));}
  });
  return {server,restore:()=>login(true),close:async()=>{closed=true;clearTimeout(retryTimer);clearTimeout(historyTimer);clearTimeout(nameTimer);stickerQueue.clear();api?.listener.stop();await new Promise(resolve=>server.close(resolve));db.close();}};
}
if(process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.umask(0o077);
  const bridge=createBridge({dataDir:process.env.DATA_DIR || '/data'});
  bridge.server.listen(8792,'0.0.0.0');
  if(existsSync(join(process.env.DATA_DIR || '/data','credentials.json'))) bridge.restore();
  for(const signal of ['SIGTERM','SIGINT']) process.on(signal,()=>bridge.close().then(()=>process.exit(0)));
}
