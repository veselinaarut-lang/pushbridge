"""Customer-portable event-driven PushBridge daemon.

Uses the customer's own authenticated GitHub CLI session. No PAT is read
from files and no maintainer repository or tunnel identity is embedded.
"""
#!/usr/bin/env python3
import base64,hashlib,hmac,http.server,json,os,re,signal,subprocess,threading,time,urllib.error,urllib.parse,urllib.request,sys,shutil
from datetime import datetime,timezone
ROOT=os.path.expanduser("~/.config/pushbridge"); CONFIG=ROOT+"/config.json"; JOURNAL=ROOT+"/journal.json"; OIDC_JTI=ROOT+"/oidc-jti.json"; LOG=ROOT+"/bridge.log"
REPO=""; BRANCH="push-bridge"; CMD="push-bridge/command.json"; RESULT="push-bridge/result.json"; WORKFLOW=".github/workflows/push-bridge.yml"; PORT=18766
stop=threading.Event(); busy=threading.Lock(); cfg={}; tunnel_proc=None
def log(s):
 line="["+datetime.now(timezone.utc).isoformat()+"] "+str(s); print(line,flush=True)
 try:
  with open(LOG,"a",encoding="utf-8") as f:f.write(line+"\n")
  os.chmod(LOG,0o600)
 except:pass
def readj(p,d):
 try:
  with open(p,encoding="utf-8") as f:return json.load(f)
 except:return d
def writej(p,o):
 t=p+".tmp"
 with open(t,"w",encoding="utf-8") as f:json.dump(o,f,ensure_ascii=False,indent=2)
 os.chmod(t,0o600);os.replace(t,p)
def api(method,path,data=None):
 if not shutil.which("gh"):raise RuntimeError("GitHub CLI (gh) is missing.")
 cmd=["gh","api","--hostname","github.com","--method",method.upper(),path.lstrip("/")]
 payload=None
 if data is not None:
  cmd.extend(["--input","-"])
  payload=json.dumps(data,separators=(",",":"),ensure_ascii=False)
 p=subprocess.run(cmd,input=payload,text=True,capture_output=True,timeout=30)
 if p.returncode:
  detail=(p.stderr or p.stdout or "GitHub CLI API request failed")[-1200:]
  raise RuntimeError("GitHub CLI API request failed: "+detail)
 if not p.stdout.strip():return {}
 try:return json.loads(p.stdout)
 except json.JSONDecodeError:raise RuntimeError("GitHub CLI returned invalid JSON") from None

def getfile(path,ref):
 q=urllib.parse.urlencode({"ref":ref});o=api("GET",f"/repos/{REPO}/contents/{path}?{q}")
 return base64.b64decode(o["content"]).decode(),o["sha"]
def putfile(path,content,msg):
 sha=None
 try:_,sha=getfile(path,BRANCH)
 except Exception as e:
  if "HTTP 404" not in str(e):raise
 d={"message":msg,"content":base64.b64encode(content.encode()).decode(),"branch":BRANCH}
 if sha:d["sha"]=sha
 return api("PUT",f"/repos/{REPO}/contents/{path}",d)
def journal():
 if not os.path.exists(JOURNAL):return {"last_sequence":0,"items":[],"active":None}
 try:
  with open(JOURNAL,encoding="utf-8") as f:j=json.load(f)
 except Exception as e:
  raise RuntimeError("Command replay journal is unreadable; refusing to execute commands.") from e
 if not isinstance(j,dict) or not isinstance(j.get("last_sequence"),int) or isinstance(j.get("last_sequence"),bool) or j["last_sequence"]<0 or not isinstance(j.get("items"),list) or j.get("active") is not None and not isinstance(j.get("active"),dict):
  raise RuntimeError("Command replay journal is corrupt; refusing to execute commands.")
 for item in j["items"]:
  if not isinstance(item,dict) or not isinstance(item.get("id"),str) or not isinstance(item.get("sequence"),int):
   raise RuntimeError("Command replay journal has invalid entries; refusing to execute commands.")
 return j
def savejournal(j):writej(JOURNAL,j)
def load():
 global cfg,REPO,BRANCH,CMD,RESULT,WORKFLOW
 os.makedirs(ROOT,mode=0o700,exist_ok=True);os.chmod(ROOT,0o700)
 cfg=readj(CONFIG,{})
 REPO=cfg.get("repo","")
 BRANCH=cfg.get("branch","push-bridge")
 if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",REPO):raise RuntimeError("Customer repository is missing or invalid.")
 if not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}",BRANCH):raise RuntimeError("Customer branch is invalid.")
 if not cfg.get("ssh_key"):raise RuntimeError("Run setup first.")
 if not shutil.which("gh"):raise RuntimeError("GitHub CLI (gh) is missing.")
 p=subprocess.run(["gh","auth","status","--hostname","github.com"],capture_output=True,text=True)
 if p.returncode:raise RuntimeError("Customer GitHub CLI login is not active; run gh auth login.")

def send(h,n,o):
 b=json.dumps(o,ensure_ascii=False).encode()
 try:
  h.send_response(n);h.send_header("Content-Type","application/json");h.send_header("Content-Length",str(len(b)));h.end_headers();h.wfile.write(b)
  return True
 except (BrokenPipeError,ConnectionResetError,ConnectionAbortedError,OSError) as e:
  log("HTTP response client disconnected: "+type(e).__name__)
  return False
OIDC_ISSUER="https://token.actions.githubusercontent.com"
OIDC_AUDIENCE="termux-push-bridge"
_jwks_cache={"at":0,"keys":{}}
_seen_jti={}
_jti_lock=threading.Lock()
def b64u(s):
 return base64.urlsafe_b64decode(s+"="*((4-len(s)%4)%4))
def verify_oidc(raw_token):
 def reject(reason):
  log("OIDC rejected: "+reason)
  return False
 try:
  parts=raw_token.split(".")
  if len(parts)!=3:return reject("malformed JWT")
  head=json.loads(b64u(parts[0]));claims=json.loads(b64u(parts[1]))
  if head.get("alg")!="RS256" or not head.get("kid"):return reject("unexpected JWT header")
  now=int(time.time())
  if claims.get("iss")!=OIDC_ISSUER:return reject("issuer mismatch")
  aud=claims.get("aud")
  if OIDC_AUDIENCE not in (aud if isinstance(aud,list) else [aud]):return reject("audience mismatch: "+repr(aud))
  exp=int(claims.get("exp",0));iat=int(claims.get("iat",0));nbf=int(claims.get("nbf",0))
  if exp<now or iat>now+60 or iat<now-600 or exp<=iat or exp-iat>600:return reject("token time invalid")
  if nbf>now+30:return reject("token not yet valid")
  if claims.get("repository")!=REPO:return reject("repository mismatch: "+repr(claims.get("repository")))
  expected_ref="refs/heads/"+BRANCH
  if claims.get("ref")!=expected_ref:return reject("ref mismatch: "+repr(claims.get("ref")))
  if claims.get("sub")!="repo:"+REPO+":ref:"+expected_ref:return reject("subject mismatch")
  if claims.get("event_name")!="push":return reject("event mismatch: "+repr(claims.get("event_name")))
  jti=claims.get("jti")
  if not isinstance(jti,str) or not jti or len(jti)>200:return reject("missing or invalid jti")
  if now-_jwks_cache["at"]>3600:
   with urllib.request.urlopen(OIDC_ISSUER+"/.well-known/jwks",timeout=15) as r:
    data=json.loads(r.read().decode())
   _jwks_cache["keys"]={x["kid"]:x for x in data.get("keys",[])}
   _jwks_cache["at"]=now
  jwk=_jwks_cache["keys"].get(head["kid"])
  if not jwk or jwk.get("kty")!="RSA":return reject("signing key not found")
  n=int.from_bytes(b64u(jwk["n"]),"big");e=int.from_bytes(b64u(jwk["e"]),"big")
  sig=int.from_bytes(b64u(parts[2]),"big");k=(n.bit_length()+7)//8
  decoded=pow(sig,e,n).to_bytes(k,"big")
  digest=hashlib.sha256((parts[0]+"."+parts[1]).encode()).digest()
  prefix=bytes.fromhex("3031300d060960864801650304020105000420")
  expected=b"\x00\x01"+b"\xff"*(k-len(prefix)-len(digest)-3)+b"\x00"+prefix+digest
  if not hmac.compare_digest(decoded,expected):return reject("RSA signature mismatch")
  with _jti_lock:
   try:
    with open(OIDC_JTI,encoding="utf-8") as jf:persisted=json.load(jf)
   except FileNotFoundError:
    persisted={}
   if not isinstance(persisted,dict):return reject("persistent replay journal is corrupt")
   if any(not isinstance(key,str) or not isinstance(value,int) for key,value in persisted.items()):return reject("persistent replay journal has invalid entries")
   if jti in persisted:return reject("replayed jti (persistent)")
   persisted={key:value for key,value in persisted.items() if value>=now}
   persisted[jti]=exp
   writej(OIDC_JTI,persisted)
   _seen_jti.update(persisted)
  log("OIDC accepted for "+REPO+" "+BRANCH)
  return True
 except Exception as ex:
  log("OIDC verification error: "+type(ex).__name__+": "+str(ex)[:200])
  return False
def getcmd(commit):
 s,_=getfile(CMD,commit);c=json.loads(s)
 if c.get("version")!=1 or c.get("status")!="ready":raise ValueError("No ready command at pushed commit.")
 if not isinstance(c.get("id"),str) or not c["id"] or len(c["id"])>120:raise ValueError("Invalid command id.")
 if not isinstance(c.get("sequence"),int) or isinstance(c.get("sequence"),bool) or c["sequence"]<1:raise ValueError("Invalid sequence.")
 if not isinstance(c.get("command"),str) or not c["command"].strip() or len(c["command"])>20000:raise ValueError("Invalid command text.")
 if c.get("approval","not_required") not in ("not_required","approved"):raise ValueError("Invalid approval flag.")
 c["timeout_seconds"]=c.get("timeout_seconds",300)
 if not isinstance(c["timeout_seconds"],int) or isinstance(c["timeout_seconds"],bool) or not 1<=c["timeout_seconds"]<=3600:raise ValueError("Invalid timeout.")
 return c
def finish(c,commit):
 started=datetime.now(timezone.utc).isoformat();jid=c["id"];j=journal()
 if any(x.get("id")==jid for x in j["items"]):log("Duplicate ignored "+jid);return
 j["active"]={"id":jid,"sequence":c["sequence"],"status":"running","started_at":started};savejournal(j);log("Executing #"+str(c["sequence"])+" "+jid)
 status="completed";rc=1;out="";err="";error=None
 p=None
 try:
  p=subprocess.Popen(["bash","-lc",c["command"]],cwd=os.path.expanduser("~"),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
  try:
   out,err=p.communicate(timeout=c["timeout_seconds"])
   rc=p.returncode;status="completed" if rc==0 else "failed"
  except subprocess.TimeoutExpired:
   status="timeout";rc=124;error="Timeout after "+str(c["timeout_seconds"])+" seconds; process group terminated"
   try:os.killpg(p.pid,signal.SIGTERM)
   except ProcessLookupError:pass
   try:out,err=p.communicate(timeout=10)
   except subprocess.TimeoutExpired:
    try:os.killpg(p.pid,signal.SIGKILL)
    except ProcessLookupError:pass
    out,err=p.communicate()
  out=(out or "")[-100000:];err=(err or "")[-100000:]
 except Exception as e:
  status="error";rc=1;out="";err="";error=type(e).__name__+": "+str(e)[:1000]
 ended=datetime.now(timezone.utc).isoformat()
 result={"version":1,"id":jid,"sequence":c["sequence"],"status":status,"started_at":started,"finished_at":ended,"exit_code":rc,"stdout":out,"stderr":err,"error":error}
 try:
  putfile(RESULT,json.dumps(result,ensure_ascii=False,indent=2),"Push bridge result "+jid)
  try:
   cur,sha=getfile(CMD,BRANCH);o=json.loads(cur)
   if o.get("id")==jid:
    o["status"]=status;o["completed_at"]=ended
    api("PUT",f"/repos/{REPO}/contents/{CMD}",{"message":"Acknowledge push bridge "+jid,"content":base64.b64encode(json.dumps(o,ensure_ascii=False,indent=2).encode()).decode(),"sha":sha,"branch":BRANCH})
  except Exception as e:log("Command ack failed: "+str(e)[:500])
 except Exception as e:result["publish_error"]=str(e)[:1000];log("Result upload failed: "+str(e)[:1000])
 j=journal();j["last_sequence"]=max(j.get("last_sequence",0),c["sequence"]);j["items"].append({"id":jid,"sequence":c["sequence"],"status":status,"finished_at":ended});j["active"]=None;savejournal(j)
 log("Finished "+jid+" status="+status+" exit="+str(rc))
def work(c,commit):
 try:finish(c,commit)
 finally:busy.release()
class H(http.server.BaseHTTPRequestHandler):
 def log_message(self,f,*a):log("HTTP "+f%a)
 def do_GET(self):
  if self.path=="/health":send(self,200,{"status":"ok","bridge":"push"})
  else:send(self,404,{"error":"not_found"})
 def do_POST(self):
  if self.path!="/webhook":send(self,404,{"error":"not_found"});return
  try:n=int(self.headers.get("Content-Length","0"))
  except:n=0
  if n<1 or n>8192:send(self,413,{"error":"body_size"});return
  raw=self.rfile.read(n)
  auth=self.headers.get("Authorization","")
  if not auth.startswith("Bearer ") or not verify_oidc(auth[7:]):send(self,401,{"error":"bad_oidc_token"});return
  try:e=json.loads(raw)
  except:send(self,400,{"error":"bad_json"});return
  if e.get("repository")!=REPO or e.get("ref")!="refs/heads/"+BRANCH:send(self,403,{"error":"wrong_repo_or_branch"});return
  commit=e.get("after","")
  if not re.fullmatch("[0-9a-f]{40}",commit):send(self,400,{"error":"bad_commit"});return
  try:age=abs(time.time()-int(e.get("timestamp",0)))
  except:age=999999
  if age>3600:send(self,401,{"error":"stale_event"});return
  if not busy.acquire(False):send(self,409,{"error":"command_in_progress"});return
  lock_owned_by_handler=True
  try:
   c=getcmd(commit);j=journal()
   if any(x.get("id")==c["id"] for x in j["items"]):
    busy.release();lock_owned_by_handler=False
    send(self,200,{"status":"duplicate","id":c["id"]});return
   if c["sequence"]<=j.get("last_sequence",0):
    busy.release();lock_owned_by_handler=False
    send(self,409,{"error":"old_sequence"});return
   worker=threading.Thread(target=work,args=(c,commit),daemon=True)
   worker.start()
   lock_owned_by_handler=False
   send(self,202,{"status":"accepted","id":c["id"],"sequence":c["sequence"]})
  except Exception as e:
   if lock_owned_by_handler:
    busy.release();lock_owned_by_handler=False
   log("Rejected event: "+str(e)[:700]);send(self,400,{"error":str(e)[:700]})
def set_workflow_url(url):
 try:
  if not url.startswith("https://") or not url.endswith(".tunnl.gg"):
   raise ValueError("Tunnel URL is not a valid HTTPS tunnl.gg address.")
  putfile("push-bridge/tunnel-url.txt",url.rstrip("/")+"\n","Configure customer tunnel URL")
  log("Customer tunnel URL written to push-bridge/tunnel-url.txt.")
 except Exception as e:log("Tunnel URL update failed: "+str(e)[:700])
def tunnel_loop():
 global tunnel_proc
 key=cfg["ssh_key"];kh=cfg["known_hosts"]
 args=["ssh","-n","-T","-i",key,"-o","IdentitiesOnly=yes","-o","UserKnownHostsFile="+kh,"-o","StrictHostKeyChecking=yes","-o","ServerAliveInterval=30","-o","ServerAliveCountMax=3","-o","ExitOnForwardFailure=yes","-R",f"80:127.0.0.1:{PORT}","stable@proxy.tunnl.gg","output=json"]
 while not stop.is_set():
  log("Starting stable tunnl.gg SSH tunnel")
  try:
   p=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
   tunnel_proc=p
   cfg["ssh_pid"]=p.pid;writej(CONFIG,cfg)
   for line in p.stdout:
    line=line.strip()
    if not line:continue
    try:
     x=json.loads(line)
     if x.get("event")=="tunnel":
      url=x.get("url","")
      if not url.startswith("https://") or not url.endswith(".tunnl.gg"):log("Unexpected tunnel URL");continue
      changed=cfg.get("tunnel_url")!=url;cfg["tunnel_url"]=url;writej(CONFIG,cfg);log("Tunnel URL "+url)
      if changed:set_workflow_url(url)
     elif x.get("event")=="request":log("Request "+str(x.get("method"))+" "+str(x.get("path"))+" => "+str(x.get("status")))
     elif x.get("event")=="notice":log("tunnl notice "+json.dumps(x)[:500])
     else:log("tunnl "+line[:500])
    except json.JSONDecodeError:log("ssh "+line[:500])
   rc=p.wait();tunnel_proc=None;log("Tunnel exited "+str(rc))
  except Exception as e:log("Tunnel error "+str(e)[:700])
  if not stop.is_set():stop.wait(8)
def keepalive():
 while not stop.wait(3300):
  u=cfg.get("tunnel_url")
  if not u:continue
  try:
   with urllib.request.urlopen(urllib.request.Request(u+"/health",headers={"User-Agent":"Termux-Push-Bridge-Keepalive"}),timeout=20) as r:log("Keepalive HTTP "+str(r.status))
  except Exception as e:log("Keepalive failed "+str(e)[:300])
def main():
 global cfg,REPO,BRANCH,CMD,RESULT,WORKFLOW
 os.makedirs(ROOT,mode=0o700,exist_ok=True);load()
 j=journal()
 if j.get("active"):
  a=j["active"];ended=datetime.now(timezone.utc).isoformat()
  res={"version":1,"id":a["id"],"sequence":a["sequence"],"status":"interrupted","started_at":a.get("started_at"),"finished_at":ended,"exit_code":125,"stdout":"","stderr":"","error":"Service restarted while command was running; command was NOT rerun."}
  try:putfile(RESULT,json.dumps(res,indent=2),"Interrupted push bridge command "+a["id"])
  except Exception as e:log("Interrupted result upload failed: "+str(e)[:500])
  j["last_sequence"]=max(j.get("last_sequence",0),a["sequence"]);j["items"].append({"id":a["id"],"sequence":a["sequence"],"status":"interrupted"});j["active"]=None;savejournal(j)
  log("Interrupted command recorded; not replayed.")
 server=http.server.ThreadingHTTPServer(("127.0.0.1",PORT),H);server.daemon_threads=True
 def shutdown(*_):
  global tunnel_proc
  stop.set()
  try:
   if tunnel_proc and tunnel_proc.poll() is None:tunnel_proc.terminate()
  except Exception:pass
  threading.Thread(target=server.shutdown,daemon=True).start()
 signal.signal(signal.SIGTERM,shutdown);signal.signal(signal.SIGINT,shutdown)
 threading.Thread(target=tunnel_loop,daemon=True).start();threading.Thread(target=keepalive,daemon=True).start()
 log(f"Listening on 127.0.0.1:{PORT}; original polling bridge untouched.")
 try:server.serve_forever(poll_interval=.5)
 finally:stop.set();server.server_close();log("Push bridge stopped.")
if __name__=="__main__":
 try:main()
 except Exception as e:print("FATAL",type(e).__name__,str(e),file=sys.stderr);raise
