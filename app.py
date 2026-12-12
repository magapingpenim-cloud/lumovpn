import os,io,secrets,string,urllib.parse
from datetime import datetime, timedelta
import qrcode,requests
from flask import Flask,render_template,request,redirect,url_for,flash,abort,send_file,session
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager,UserMixin,login_user,logout_user,login_required,current_user
from werkzeug.security import generate_password_hash,check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from sqlalchemy import func, inspect, text, or_
from html import escape
from authlib.integrations.flask_client import OAuth
import jwt
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
# Refuse to start with a publicly known fallback signing key.
_secret_key=os.getenv("SECRET_KEY","").strip()
if len(_secret_key)<32 or _secret_key=="dev-only-change-me":
 raise RuntimeError("SECRET_KEY must be configured with a unique random value of at least 32 characters.")
app=Flask(__name__); app.config["SECRET_KEY"]=_secret_key
# Trust only the platform proxy address/protocol headers; never accept forwarded host values.
app.wsgi_app=ProxyFix(app.wsgi_app,x_for=1,x_proto=1)
app.config.update(SESSION_COOKIE_SECURE=True,SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE="Lax",PERMANENT_SESSION_LIFETIME=timedelta(hours=8))
csrf=CSRFProtect(app)
limiter=Limiter(get_remote_address,app=app,default_limits=[],storage_uri=os.getenv("RATELIMIT_STORAGE_URI","memory://"),headers_enabled=True)
dburl=os.getenv("DATABASE_URL","sqlite:///flankvpn.db")
# Render PostgreSQL URLs use psycopg2, which is installed via psycopg2-binary.
if dburl.startswith("postgres://"):
 dburl=dburl.replace("postgres://","postgresql+psycopg2://",1)
elif dburl.startswith("postgresql://"):
 dburl=dburl.replace("postgresql://","postgresql+psycopg2://",1)
app.config["SQLALCHEMY_DATABASE_URI"]=dburl; app.config["SQLALCHEMY_TRACK_MODIFICATIONS"]=False; app.config["SEND_FILE_MAX_AGE_DEFAULT"]=86400
app.config["PAYMENT_RECIPIENT"] = os.getenv("PAYMENT_RECIPIENT", "")
# Apple uses a cross-site form_post callback; production must allow the secure session cookie.
oauth = OAuth(app)
oauth.register(name="google", client_id=os.getenv("GOOGLE_CLIENT_ID"), client_secret=os.getenv("GOOGLE_CLIENT_SECRET"), server_metadata_url="https://accounts.google.com/.well-known/openid-configuration", client_kwargs={"scope":"openid email profile"})
db=SQLAlchemy(app); lm=LoginManager(app); lm.login_view="login"
def _tariff_price(months):
 if months==1: return 249
 if months==2: return 499
 if months==3: return 749
 return int(round(749+(months-3)*(2199-749)/9))

def _month_title(months):
 if months==1: return "1 месяц"
 if months in (2,3,4): return f"{months} месяца"
 return f"{months} месяцев"

TARIFFS={"trial":{"months":0,"days":1,"price":0,"title":"Пробный период — 1 день бесплатно"}}
for _months in range(1,13):
 _price=_tariff_price(_months)
 _regular=249*_months
 TARIFFS[str(_months)]={"months":_months,"price":_price,"title":_month_title(_months),
  "discount":max(0,int(round((_regular-_price)/_regular*100))),
  "save":max(0,_regular-_price)}
PAYMENTS={"sbp":{"title":"СБП","detail":os.getenv("PAYMENT_SBP_PHONE","Настройте PAYMENT_SBP_PHONE")},"card":{"title":"Банковская карта","detail":os.getenv("PAYMENT_CARD_NUMBER","Настройте PAYMENT_CARD_NUMBER")}}

def notify_admin_telegram(message):
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 chat_id=os.getenv("TELEGRAM_CHAT_ID","").strip()
 if not token or not chat_id:
  app.logger.info("Telegram notifications are disabled: missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
  return False
 try:
  response=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",
   json={"chat_id":chat_id,"text":message,"disable_web_page_preview":True},timeout=10)
  response.raise_for_status()
  data=response.json()
  if not data.get("ok"): raise RuntimeError("Telegram Bot API did not confirm the message.")
  return True
 except Exception:
  app.logger.exception("Telegram admin notification failed")
  return False

# Administrative email alerts; never block a request on the email provider.
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
_admin_mail_pool=ThreadPoolExecutor(max_workers=2)
_admin_mail_slots=BoundedSemaphore(32)
def send_welcome_email(user):
 if not db.session.get(LifecycleMail,user.id):
  db.session.add(LifecycleMail(user_id=user.id)); db.session.commit()
 email=str(user.email)
 uid=str(user.id)
 key=os.getenv("RESEND_API_KEY","").strip()
 sender=os.getenv("RESEND_FROM_EMAIL","").strip()
 if not key or not sender or email.endswith("@telegram.flankvpn.local"): return
 if not _admin_mail_slots.acquire(blocking=False): return
 def deliver():
  try:
   response=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+key,"Idempotency-Key":"flankvpn-welcome-"+uid},json={"from":sender,"to":[email],"subject":"Добро пожаловать в FlankVPN!","text":"Твой аккаунт создан. Получи 1 день бесплатно: https://flankvpn.ru/trial. Установи 4net Proxy / OneXray (iPhone) или v2RayTun (Android / Windows), получи ссылку и добавь её в приложение.","html":"<h2>🐱 Добро пожаловать в FlankVPN!</h2><p>Твой аккаунт создан. Попробуй 1 день бесплатно, без банковской карты.</p><p><a style='background:#5950e5;color:white;padding:12px 20px;border-radius:8px;text-decoration:none' href='https://flankvpn.ru/trial'>Получить 1 день бесплатно</a></p><p>Установи 4net Proxy / OneXray (iPhone) или v2RayTun (Android / Windows), получи персональную ссылку и добавь её в приложение.</p>"},timeout=(3,10))
   response.raise_for_status()
  except Exception as exc:
   app.logger.warning("Welcome email failed: %s",type(exc).__name__)
  finally: _admin_mail_slots.release()
 try: _admin_mail_pool.submit(deliver)
 except Exception: _admin_mail_slots.release()

def notify_admin_email(event, detail, key):
 api_key=os.getenv("RESEND_API_KEY","").strip()
 sender=os.getenv("RESEND_FROM_EMAIL","").strip()
 recipient=os.getenv("ADMIN_NOTIFICATION_EMAIL","magapingpenim@gmail.com").strip()
 if not api_key or not sender or not recipient: return
 if not _admin_mail_slots.acquire(blocking=False):
  app.logger.warning("Admin email queue full; alert skipped")
  return
 def deliver():
  try:
   response=requests.post("https://api.resend.com/emails",
    headers={"Authorization":"Bearer "+api_key,"Idempotency-Key":"flankvpn-admin-"+key},
    json={"from":sender,"to":[recipient],"subject":"FlankVPN — "+event,"text":detail},timeout=8)
   response.raise_for_status()
  except Exception:
   app.logger.warning("Admin email delivery failed for %s",key)
  finally:
   _admin_mail_slots.release()
 try: _admin_mail_pool.submit(deliver)
 except Exception:
  _admin_mail_slots.release()
  app.logger.warning("Could not queue admin email")

@app.after_request
def notify_site_visit(response):
 if request.method=="GET" and request.endpoint in ("index","tariffs","connection","support","business","login","register","dashboard") and response.status_code==200:
  if not session.get("admin_visit_notified") and not request.headers.get("Purpose","").lower()=="prefetch":
   if not session.get("flankadmin"):
    try:
     db.session.add(SiteVisit())
     db.session.commit()
    except Exception:
     db.session.rollback()
     app.logger.exception("Could not record site visit")
   session["admin_visit_notified"]=True
   notify_admin_email("Новое посещение сайта","Посещение FlankVPN. Время UTC: "+datetime.utcnow().isoformat(timespec="seconds"),"visit-"+secrets.token_hex(16))
  if request.args.get("source")=="telegram" and not session.get("bot_site_visit_notified") and not session.get("flankadmin"):
   try:
    db.session.add(BotSiteVisit()); db.session.commit()
    session["bot_site_visit_notified"]=True
   except Exception:
    db.session.rollback()
    app.logger.exception("Could not record bot referral")
 return response

def funnel_mark(stage, order_id=None, user_id=None):
 if session.get("flankadmin"): return
 try:
  sid=session.get("funnel_id")
  row=db.session.get(FunnelSession,sid) if sid else None
  now=datetime.utcnow()
  if not row or row.last_seen<now-timedelta(minutes=30):
   sid=secrets.token_hex(16)
   row=FunnelSession(id=sid,source="telegram" if request.args.get("source")=="telegram" else "website",last_seen=now)
   db.session.add(row); db.session.flush()
   session["funnel_id"]=sid
  row.last_seen=now
  if user_id: row.user_id=user_id
  if not db.session.get(FunnelEvent,(sid,"visit")):
   db.session.add(FunnelEvent(session_id=sid,stage="visit"))
  if stage!="visit" and not db.session.get(FunnelEvent,(sid,stage)):
   db.session.add(FunnelEvent(session_id=sid,stage=stage))
  if order_id and not db.session.get(FunnelOrder,order_id):
   db.session.add(FunnelOrder(order_id=order_id,session_id=sid))
  db.session.commit()
 except Exception:
  db.session.rollback()
  app.logger.exception("Funnel tracking failed")

@app.after_request
def funnel_page(response):
 if request.method=="GET" and response.status_code==200 and not session.get("flankadmin") and request.headers.get("Purpose","").lower()!="prefetch":
  stage={"index":"home","register":"register","verify_email":"verify","tariffs":"tariffs","payment":"payment","dashboard":"dashboard","login":"login","connection":"connection","business":"business","support":"support"}.get(request.endpoint)
  if stage: funnel_mark(stage,user_id=current_user.id if current_user.is_authenticated else None)
 return response

def send_subscription_email(order):
 api_key=os.getenv("RESEND_API_KEY","").strip()
 sender=os.getenv("RESEND_FROM_EMAIL","").strip()
 sub_url=(order.subscription_url or "").strip()
 if not api_key or not sender or not order.email or not sub_url:
  app.logger.error("Subscription email not sent: missing Resend setting, email, or subscription URL for order %s.",order.id)
  return False
 display_name=(order.nickname or "").strip()
 if (not display_name or display_name.startswith("user_")) and order.email:
  display_name=order.email.split("@",1)[0]
 safe_nick=escape(display_name or "друг")
 safe_url=escape(sub_url,quote=True)
 subject="Твой пробный период FlankVPN готов" if order.tariff_key=="trial" else "Спасибо за оплату — FlankVPN"
 trial_note=f"<p><strong>Пробный период:</strong> {order.requested_days or (10 if order.amount else 1)} дн. с момента подключения.</p>" if order.tariff_key=="trial" else ""
 html_body=f"""
 <div style="margin:0;background:#f2f6fc;padding:28px 12px;font-family:Arial,Helvetica,sans-serif;color:#10203a">
  <div style="max-width:560px;margin:0 auto;background:#fff;border:1px solid #dce7f5;border-radius:20px;overflow:hidden">
   <div style="padding:26px 28px;background:#081529;color:#fff">
    <div style="font-size:12px;letter-spacing:3px;color:#8fe1ff;font-weight:bold">FLANKVPN</div>
    <h1 style="font-size:25px;margin:12px 0 6px">{"Бесплатный доступ активирован!" if order.amount==0 else "Спасибо за оплату!"}</h1>\n    <p style="margin:0;color:#d4e3f7">{"Твои 24 часа VPN готовы к подключению." if order.amount==0 else "Спасибо, что выбрал FlankVPN. Твой платёж подтверждён, а подписка готова к подключению."}</p>
    <p style="margin:0;color:#d4e3f7">Заказ #{order.id}</p>
   </div>
   <div style="padding:28px">
    <p>Привет, <strong>{safe_nick}</strong>! VPN-доступ создан.</p>
    {trial_note}
    <p>Нажми кнопку ниже, чтобы открыть ссылку подписки и импортировать её в совместимый VPN-клиент.</p>
    <p style="text-align:center;margin:28px 0">
     <a href="{safe_url}" style="display:inline-block;padding:14px 22px;border-radius:12px;color:#fff;background:#1769ff;text-decoration:none;font-weight:bold">Открыть подписку</a>
    </p>
    <p style="font-size:12px;color:#5c6d85">Если кнопка не открывается, скопируй эту ссылку:</p>
    <p style="font-size:12px;line-height:1.6;word-break:break-all"><a href="{safe_url}">{safe_url}</a></p>
    <p style="font-size:12px;color:#718099;margin-top:24px">Если ты не оформлял заказ, можешь проигнорировать это письмо.</p>
   </div>
  </div>
 </div>
 """
 text_body=(f"FlankVPN: пробный период. Заказ #{order.id}. " if order.tariff_key=="trial" else f"Спасибо за оплату FlankVPN! Заказ #{order.id}. Твой платёж подтверждён, подписка готова. ") + f"Ссылка подписки: {sub_url}"
 try:
  response=requests.post("https://api.resend.com/emails",
   headers={"Authorization":"Bearer "+api_key,"Content-Type":"application/json",
    "Idempotency-Key":f"flankvpn-subscription-order-{order.id}"},
   json={"from":sender,"to":[order.email],"subject":subject,"html":html_body,"text":text_body},
   timeout=15)
  response.raise_for_status()
  return True
 except Exception:
  app.logger.exception("Failed to email subscription for order %s to %s.",order.id,order.email)
  return False
class StarsNotice(db.Model):
 recipient_key=db.Column(db.String(255),primary_key=True)

class StarsChannelRequest(db.Model):
 telegram_id=db.Column(db.String(40),primary_key=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

def stars_channel_verified(tid,token):
 if db.session.get(StarsChannelRequest,tid): return True
 channel=os.getenv("STARS_CHANNEL_ID","").strip()
 if not channel: return False
 try:
  response=requests.post("https://api.telegram.org/bot"+token+"/getChatMember",json={"chat_id":channel,"user_id":int(tid)},timeout=(3,5))
  data=response.json()
  member=data.get("result") or {}
  return bool(data.get("ok") and (member.get("status") in ("creator","administrator","member") or (member.get("status")=="restricted" and member.get("is_member"))))
 except Exception:
  return False

class StarsEntry(db.Model):
 telegram_id=db.Column(db.String(40),primary_key=True)
 user_id=db.Column(db.Integer,nullable=False,unique=True,index=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class StarsContest(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 winner=db.Column(db.String(40),nullable=True)

def stars_active(user):
 return bool(user and user.subscription_expires_at and user.subscription_expires_at>datetime.utcnow())

def stars_user(tid):
 linked=TelegramAccount.query.filter_by(telegram_id=tid).first()
 return db.session.get(User,linked.user_id) if linked else User.query.filter_by(email="telegram_"+tid+"@telegram.flankvpn.local").first()

@app.route("/giveaway")
def stars_giveaway():
 return render_template("giveaway.html", contest=db.session.get(StarsContest,1))

@app.route("/admin/giveaway",methods=["GET","POST"])
def stars_admin():
 if not is_admin(): return redirect(url_for("admin_login"))
 contest=db.session.get(StarsContest,1)
 entries=StarsEntry.query.all()
 eligible=[e for e in entries if stars_active(stars_user(e.telegram_id))]
 if request.method=="POST" and not contest and eligible:
  winner=secrets.choice(eligible).telegram_id
  db.session.add(StarsContest(id=1,winner=winner))
  from sqlalchemy.exc import IntegrityError
  try: db.session.commit()
  except IntegrityError: db.session.rollback()
  return redirect(url_for("stars_admin"))
 contact=db.session.get(TelegramContact,contest.winner) if contest and contest.winner else None
 return render_template("giveaway_admin.html",contest=contest,count=len(entries),eligible=len(eligible),winner_username=contact.username if contact else None)

class TelegramContact(db.Model):
 telegram_id=db.Column(db.String(40),primary_key=True)
 username=db.Column(db.String(64),nullable=True)

class BotVisitor(db.Model):
 telegram_id=db.Column(db.String(40),primary_key=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class BotSiteVisit(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False,index=True)

class FunnelSession(db.Model):
 id=db.Column(db.String(40),primary_key=True)
 source=db.Column(db.String(16),nullable=False,default="website")
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False,index=True)
 last_seen=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 user_id=db.Column(db.Integer,nullable=True,index=True)

class FunnelEvent(db.Model):
 session_id=db.Column(db.String(40),db.ForeignKey("funnel_session.id"),primary_key=True)
 stage=db.Column(db.String(40),primary_key=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class FunnelOrder(db.Model):
 order_id=db.Column(db.Integer,primary_key=True)
 session_id=db.Column(db.String(40),db.ForeignKey("funnel_session.id"),nullable=False,index=True)

class SiteVisit(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False,index=True)

class User(UserMixin,db.Model):
 id=db.Column(db.Integer,primary_key=True); nickname=db.Column(db.String(40),unique=True,nullable=False); email=db.Column(db.String(160),unique=True,nullable=False); password_hash=db.Column(db.String(255),nullable=False); google_sub=db.Column(db.String(255),unique=True,nullable=True,index=True); apple_sub=db.Column(db.String(255),unique=True,nullable=True,index=True); h1_client_name=db.Column(db.String(100),unique=True,nullable=True,index=True); h1_subscription_url=db.Column(db.Text,nullable=True); subscription_expires_at=db.Column(db.DateTime,nullable=True,index=True); reminder_email_sent_for=db.Column(db.String(32),nullable=True); reminder_telegram_sent_for=db.Column(db.String(32),nullable=True); expiry_notice_telegram_sent_for=db.Column(db.String(32),nullable=True); referral_code=db.Column(db.String(20),unique=True,nullable=True,index=True); referred_by_user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=True,index=True)
 def set_password(self,p): self.password_hash=generate_password_hash(p)
 def check_password(self,p): return check_password_hash(self.password_hash,p)
class Order(db.Model):
 id=db.Column(db.Integer,primary_key=True); user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False); nickname=db.Column(db.String(40),nullable=False); email=db.Column(db.String(160),nullable=False); tariff_key=db.Column(db.String(8),nullable=False); amount=db.Column(db.Integer,nullable=False); payment_method=db.Column(db.String(12),nullable=False); status=db.Column(db.String(24),default="awaiting_payment"); created_at=db.Column(db.DateTime,default=datetime.utcnow); subscription_url=db.Column(db.Text); error_message=db.Column(db.Text); requested_days=db.Column(db.Integer); telegram_id=db.Column(db.String(40),nullable=True,index=True); yookassa_payment_id=db.Column(db.String(100),nullable=True,index=True); promo_code=db.Column(db.String(40),nullable=True); discount_percent=db.Column(db.Integer,nullable=False,default=0); requested_devices=db.Column(db.Integer,nullable=False,default=3); traffic_limit_gb=db.Column(db.Integer,nullable=False,default=0)
 user=db.relationship("User",backref=db.backref("orders",lazy=True))

class FinanceExpense(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 title=db.Column(db.String(160),nullable=False)
 kopecks=db.Column(db.BigInteger,nullable=False)
 start_date=db.Column(db.Date,nullable=False)
 end_date=db.Column(db.Date,nullable=True)
 interval_count=db.Column(db.Integer,nullable=False,default=1)
 interval_unit=db.Column(db.String(12),nullable=False,default="once")

class RegistrationReminder(db.Model):
 email=db.Column(db.String(160),primary_key=True)
 due_at=db.Column(db.DateTime,nullable=False,index=True)
 sent_at=db.Column(db.DateTime,nullable=True)

class LifecycleMail(db.Model):
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),primary_key=True)
 enrolled_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 first_sent=db.Column(db.Boolean,default=False,nullable=False)
 second_sent=db.Column(db.Boolean,default=False,nullable=False)
 expired_sent=db.Column(db.Boolean,default=False,nullable=False)

class TrialClaim(db.Model):
 identity=db.Column(db.String(200),primary_key=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

def reserve_trial(user,telegram_id=None):
 from sqlalchemy.exc import IntegrityError
 email=user.email.strip().lower()
 ids={str(telegram_id)} if telegram_id else set()
 if email.startswith("telegram_") and email.endswith("@telegram.flankvpn.local"):
  ids.add(email[len("telegram_"):].split("@",1)[0])
 linked=TelegramAccount.query.filter_by(user_id=user.id).first()
 if linked: ids.add(linked.telegram_id)
 keys={"email:"+email,"user:"+str(user.id)} | {"telegram:"+i for i in ids}
 conditions=[Order.user_id==user.id,func.lower(Order.email)==email]
 if ids: conditions.append(Order.telegram_id.in_(ids))
 if Order.query.filter(Order.tariff_key=="trial",or_(*conditions)).first(): return False
 try:
  with db.session.begin_nested():
   for key in sorted(keys): db.session.add(TrialClaim(identity=key))
   db.session.flush()
  return True
 except IntegrityError:
  return False

def activate_free_trial(user,telegram_id=None):
 # Reserve the identity before provisioning; never issue a second trial on retry.
 if user.subscription_expires_at or user.h1_client_name or Order.query.filter_by(user_id=user.id,status="active").first() or not reserve_trial(user,telegram_id):
  db.session.rollback()
  return None
 order=Order(user_id=user.id,nickname=user.nickname,email=user.email if not user.email.endswith("@telegram.flankvpn.local") else "",telegram_id=telegram_id,tariff_key="trial",amount=0,payment_method="free",status="processing",requested_days=1,requested_devices=3,traffic_limit_gb=0)
 db.session.add(order)
 db.session.commit()
 oid=order.id
 try:
  provision(order)
 except Exception:
  db.session.rollback()
  order=db.session.get(Order,oid)
  if order and order.status!="active":
   order.status="error"; order.error_message="Не удалось выдать бесплатный пробный доступ. Проверь H1 перед повторной выдачей."
   db.session.commit()
  app.logger.exception("Free trial provisioning failed for order %s",oid)
 return db.session.get(Order,oid)

class CustomerReview(db.Model):
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),primary_key=True)
 rating=db.Column(db.Integer,nullable=False)
 body=db.Column(db.String(1000),nullable=False)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 approved=db.Column(db.Boolean,default=False,nullable=False)

def save_customer_review(user,rating,body):
 if not user or not Order.query.filter_by(user_id=user.id,status="active").first():
  return "Отзыв доступен после активации подписки."
 if not 1<=rating<=5 or not 5<=len(body)<=1000:
  return "Укажи оценку от 1 до 5 и текст от 5 до 1000 символов."
 row=db.session.get(CustomerReview,user.id)
 if not row:
  row=CustomerReview(user_id=user.id)
  db.session.add(row)
 row.rating=rating; row.body=body; row.approved=False; row.created_at=datetime.utcnow()
 db.session.commit()
 return None

class ClientMigrationNotice(db.Model):
 recipient_key=db.Column(db.String(200),primary_key=True)
 status=db.Column(db.String(20),nullable=False,default="claimed")

class SubscriptionNotice(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False,index=True)
 expiry_date=db.Column(db.String(10),nullable=False)
 days_left=db.Column(db.Integer,nullable=False)
 channel=db.Column(db.String(12),nullable=False)
 sent_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 __table_args__=(db.UniqueConstraint("user_id","expiry_date","days_left","channel",name="uq_subscription_notice_stage"),)

class PromoCode(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 code=db.Column(db.String(40),unique=True,nullable=False,index=True)
 discount_percent=db.Column(db.Integer,nullable=False,default=0)
 active=db.Column(db.Boolean,nullable=False,default=True)
 usage_limit=db.Column(db.Integer,nullable=True)
 expires_at=db.Column(db.DateTime,nullable=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class BusinessRequest(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 company=db.Column(db.String(120),nullable=False)
 contact_name=db.Column(db.String(100),nullable=False)
 email=db.Column(db.String(160),nullable=False,index=True)
 seats=db.Column(db.Integer,nullable=False)
 months=db.Column(db.Integer,nullable=False)
 comment=db.Column(db.String(1200),nullable=True)
 status=db.Column(db.String(24),nullable=False,default="new")
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class PromoCodeRedemption(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 promo_code_id=db.Column(db.Integer,db.ForeignKey("promo_code.id"),nullable=False)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False)
 order_id=db.Column(db.Integer,db.ForeignKey("order.id"),unique=True,nullable=False)
 redeemed_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 __table_args__=(db.UniqueConstraint("promo_code_id","user_id",name="uq_promo_redemption_user_code"),)
class ReferralReward(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 referrer_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False,index=True)
 referred_user_id=db.Column(db.Integer,db.ForeignKey("user.id"),unique=True,nullable=False,index=True)
 days=db.Column(db.Integer,nullable=False,default=30)
 status=db.Column(db.String(20),nullable=False,default="processing")
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 applied_at=db.Column(db.DateTime,nullable=True)
 referrer=db.relationship("User",foreign_keys=[referrer_id])
 referred_user=db.relationship("User",foreign_keys=[referred_user_id])

class EmailVerification(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 email=db.Column(db.String(160),nullable=False,index=True)
 nickname=db.Column(db.String(40),nullable=False)
 password_hash=db.Column(db.String(255),nullable=False)
 code_hash=db.Column(db.String(255),nullable=False)
 expires_at=db.Column(db.DateTime,nullable=False)
 attempts=db.Column(db.Integer,default=0)
 created_at=db.Column(db.DateTime,default=datetime.utcnow)


class PasswordResetToken(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False,index=True)
 token_hash=db.Column(db.String(255),nullable=False,unique=True)
 expires_at=db.Column(db.DateTime,nullable=False,index=True)
 used_at=db.Column(db.DateTime,nullable=True)
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 user=db.relationship("User")


class GameState(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),unique=True,nullable=False)
 coins=db.Column(db.Integer,default=0,nullable=False)
 click_power=db.Column(db.Integer,default=1,nullable=False)
 income_per_second=db.Column(db.Integer,default=0,nullable=False)
 autoclicker=db.Column(db.Boolean,default=False,nullable=False)
 contest_points=db.Column(db.Integer,default=0,nullable=False)
 redeem_count=db.Column(db.Integer,default=0,nullable=False)
 last_tick=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 user=db.relationship("User",backref=db.backref("game_state",uselist=False))

class GamePurchase(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False)
 nickname=db.Column(db.String(40),nullable=False)
 email=db.Column(db.String(160),nullable=False)
 item_key=db.Column(db.String(40),nullable=False)
 amount=db.Column(db.Integer,nullable=False,default=100)
 payment_method=db.Column(db.String(12),nullable=False)
 status=db.Column(db.String(24),nullable=False,default="awaiting_payment")
 created_at=db.Column(db.DateTime,default=datetime.utcnow)
 user=db.relationship("User",backref=db.backref("game_purchases",lazy=True))


class SupportMessage(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=True)
 nickname=db.Column(db.String(80),nullable=False)
 email=db.Column(db.String(160),nullable=False,default="")
 message=db.Column(db.Text,nullable=False)
 reply=db.Column(db.Text,nullable=True)
 replied_at=db.Column(db.DateTime,nullable=True)
 status=db.Column(db.String(20),nullable=False,default="new")
 created_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 user=db.relationship("User",backref=db.backref("support_messages",lazy=True))


class TelegramWebLogin(db.Model):
 token=db.Column(db.String(64),primary_key=True)
 expires_at=db.Column(db.DateTime,nullable=False)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=True)
 used=db.Column(db.Boolean,default=False,nullable=False)

class TelegramAccount(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 telegram_id=db.Column(db.String(40),unique=True,nullable=False,index=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),unique=True,nullable=False)
 linked_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
 user=db.relationship("User",backref=db.backref("telegram_account",uselist=False))

class TelegramCheckoutDraft(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 telegram_id=db.Column(db.String(40),unique=True,nullable=False,index=True)
 nickname=db.Column(db.String(40),nullable=True)
 pending_tariff=db.Column(db.String(8),nullable=True)
 awaiting_nickname=db.Column(db.Boolean,default=False,nullable=False)
 awaiting_promo=db.Column(db.Boolean,default=False,nullable=False)
 promo_code=db.Column(db.String(40),nullable=True)
 updated_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class TelegramLinkCode(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=False,index=True)
 code=db.Column(db.String(12),unique=True,nullable=False,index=True)
 expires_at=db.Column(db.DateTime,nullable=False)
 used=db.Column(db.Boolean,default=False,nullable=False)

class TelegramAuthSession(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 telegram_id=db.Column(db.String(40),unique=True,nullable=False,index=True)
 stage=db.Column(db.String(24),nullable=False)
 email=db.Column(db.String(160),nullable=True)
 password_hash=db.Column(db.String(255),nullable=True)
 code_hash=db.Column(db.String(255),nullable=True)
 expires_at=db.Column(db.DateTime,nullable=True)
 attempts=db.Column(db.Integer,nullable=False,default=0)
 updated_at=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class GameCampaign(db.Model):
 id=db.Column(db.Integer,primary_key=True)
 start_at=db.Column(db.DateTime,nullable=False)
 end_at=db.Column(db.DateTime,nullable=False)
 winner_user_id=db.Column(db.Integer,db.ForeignKey("user.id"),nullable=True)
 winner_user=db.relationship("User")
 prize_order_id=db.Column(db.Integer,nullable=True)

def get_game_campaign():
 campaign=db.session.get(GameCampaign,1)
 if not campaign:
  now=datetime.utcnow()
  campaign=GameCampaign(id=1,start_at=now,end_at=now+timedelta(days=30))
  db.session.add(campaign)
  try:
   db.session.commit()
  except Exception:
   db.session.rollback()
   campaign=db.session.get(GameCampaign,1)
 return campaign

GAME_UPGRADES={"power":{"title":"Сильнее удар","base":35,"description":"+1 монета за каждый клик"},"income":{"title":"Пассивный доход","base":80,"description":"+1 монета в секунду"}}
COINS_PER_VPN_DAY=10000

def game_state_for(user):
 state=GameState.query.filter_by(user_id=user.id).first()
 if not state:
  state=GameState(user_id=user.id); db.session.add(state); db.session.commit()
 now=datetime.utcnow()
 campaign=get_game_campaign()
 previous_tick=state.last_tick
 elapsed=max(0,min(int((now-previous_tick).total_seconds()),43200))
 if elapsed:
  rate=state.income_per_second + (state.click_power if state.autoclicker else 0)
  state.coins += elapsed*rate
  contest_start=max(previous_tick,campaign.start_at)
  contest_end=min(now,campaign.end_at)
  contest_seconds=max(0,int((contest_end-contest_start).total_seconds()))
  if contest_seconds:
   state.contest_points += contest_seconds*rate
  state.last_tick=now
  db.session.commit()
 return state

@lm.user_loader
def load_user(uid): return db.session.get(User,int(uid))
def is_admin(): return bool(session.get("flankadmin"))

def record_promo_redemption(order):
 if not order.promo_code or not order.discount_percent: return
 promo=PromoCode.query.filter_by(code=order.promo_code).first()
 if not promo: return
 existing=PromoCodeRedemption.query.filter_by(order_id=order.id).first()
 if existing: return
 already=PromoCodeRedemption.query.filter_by(promo_code_id=promo.id,user_id=order.user_id).first()
 if already: return
 try:
  db.session.add(PromoCodeRedemption(promo_code_id=promo.id,user_id=order.user_id,order_id=order.id))
  db.session.commit()
 except Exception:
  db.session.rollback()
  app.logger.exception("Could not record promo redemption for order %s",order.id)
def ensure_referral_code(user):
 if user.referral_code: return user.referral_code
 for _ in range(10):
  code=secrets.token_urlsafe(8).replace("-","").replace("_","")[:10].upper()
  if not User.query.filter_by(referral_code=code).first():
   user.referral_code=code
   db.session.commit()
   return code
 raise RuntimeError("Could not create a unique referral code.")

def award_referral_reward(order):
 if not order or order.status!="active" or order.amount<=0 or order.tariff_key in ("trial","referral"): return False
 referred=db.session.get(User,order.user_id)
 if not referred or not referred.referred_by_user_id or referred.referred_by_user_id==referred.id: return False
 if ReferralReward.query.filter_by(referred_user_id=referred.id).first(): return False
 referrer=db.session.get(User,referred.referred_by_user_id)
 if not referrer or not referrer.h1_client_name:
  app.logger.warning("Referral reward skipped: referrer VPN client unavailable for user %s",referred.id)
  return False
 reward=ReferralReward(referrer_id=referrer.id,referred_user_id=referred.id,days=10,status="processing")
 db.session.add(reward)
 try: db.session.commit()
 except Exception:
  db.session.rollback(); app.logger.exception("Could not reserve referral reward"); return False
 base=os.getenv("H1_API_BASE","").rstrip("/")
 token=os.getenv("H1_API_TOKEN","").strip()
 if not base or not token:
  reward.status="failed"; db.session.commit(); return False
 headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
 try:
  response=requests.patch(base+"/edit",headers=headers,json={"name":referrer.h1_client_name,"days":10},timeout=25)
  response.raise_for_status()
  data=response.json()
  if data.get("ok") is False: raise RuntimeError("H1 rejected referral reward.")
  expiry=None
  try:
   info=requests.get(base+"/info",headers=headers,params={"name":referrer.h1_client_name},timeout=25)
   info.raise_for_status()
   client=info.json().get("client",info.json())
   expiry=extract_subscription_expiry(client)
  except Exception:
   app.logger.warning("Could not refresh referrer expiry after successful H1 reward; using local date.",exc_info=True)
  if expiry: referrer.subscription_expires_at=expiry
  elif referrer.subscription_expires_at and referrer.subscription_expires_at>datetime.utcnow():
   referrer.subscription_expires_at=referrer.subscription_expires_at+timedelta(days=10)
  else: referrer.subscription_expires_at=datetime.utcnow()+timedelta(days=10)
  reward.status="applied"; reward.applied_at=datetime.utcnow(); db.session.commit()
  linked=TelegramAccount.query.filter_by(user_id=referrer.id).first()
  bot_token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
  chat_id=linked.telegram_id if linked else None
  if not chat_id:
   last_order=Order.query.filter_by(user_id=referrer.id).filter(Order.telegram_id.isnot(None)).order_by(Order.id.desc()).first()
   chat_id=last_order.telegram_id if last_order else None
  if not chat_id and referrer.email.startswith("telegram_") and referrer.email.endswith("@telegram.flankvpn.local"):
   chat_id=referrer.email[len("telegram_"):].split("@",1)[0]
  if chat_id and bot_token:
   try:
    requests.post("https://api.telegram.org/bot"+bot_token+"/sendMessage",json={"chat_id":chat_id,"text":"🎁 Твой друг впервые оплатил FlankVPN! Тебе начислено 10 дополнительных дней подписки."},timeout=10).raise_for_status()
   except Exception: app.logger.exception("Referral reward notification failed")
  return True
 except Exception:
  db.session.rollback()
  failed=db.session.get(ReferralReward,reward.id)
  if failed: failed.status="failed"; db.session.commit()
  app.logger.exception("Could not apply referral reward for referred user %s",referred.id)
  return False

@app.context_processor
def globals_(): return {"tariffs":TARIFFS,"payments":PAYMENTS}

@app.after_request
def prevent_auth_page_cache(response):
 if response.mimetype=="text/html" or request.path in ("/login","/register","/verify-email","/telegram/sign-in"):
  response.headers["Cache-Control"]="no-store, no-cache, must-revalidate, max-age=0"
  response.headers["Pragma"]="no-cache"
  response.headers["Expires"]="0"
 return response
@app.after_request
def apply_security_headers(response):
 response.headers.setdefault("X-Content-Type-Options","nosniff")
 response.headers.setdefault("X-Frame-Options","DENY")
 response.headers.setdefault("Referrer-Policy","strict-origin-when-cross-origin")
 response.headers.setdefault("Permissions-Policy","camera=(), microphone=(), geolocation=()")
 if request.is_secure:
  response.headers.setdefault("Strict-Transport-Security","max-age=31536000; includeSubDomains")
 return response

@app.errorhandler(CSRFError)
def handle_csrf_error(error):
 if request.endpoint in ("login","register","telegram_sign_in","verify_email","forgot_password"):
  flash("Сессия истекла или браузер не сохранил cookies. Повтори действие в этом браузере.","error")
  return redirect(url_for(request.endpoint),code=303)
 return "Сессия истекла. Обнови страницу и повтори действие.",400

@app.route("/trial")
def trial_intro():
 if current_user.is_authenticated:
  return redirect(url_for("dashboard"))
 final_step=request.args.get("step")=="2"
 return render_template("trial_intro.html",final_step=final_step)

@app.route("/")
def index():
 if current_user.is_authenticated: return redirect(url_for("dashboard"))
 return render_template("index.html")
@app.route("/business")
def business():
 prices={str(month):int(_tariff_price(month)) for month in range(1,37)}
 return render_template("business.html",business_prices=prices)
 
@app.route("/tariffs")
def tariffs():
 if not current_user.is_authenticated: return redirect(url_for("login"))
 return render_template("tariffs.html")
@app.route("/connection")
def connection(): return render_template("connection.html")
@app.route("/support")
def support(): return render_template("support.html")
@app.route("/register",methods=["GET","POST"])
@limiter.limit("3 per hour",methods=["POST"])
def register():
 if current_user.is_authenticated:
  return redirect(url_for("dashboard"))
 if request.method=="POST":
  email=request.form.get("email","").strip().lower(); nickname=request.form.get("nickname","").strip(); pw=request.form.get("password",""); confirm_pw=request.form.get("confirm_password","")
  if "@" not in email or len(email)>160 or len(pw)<8:
   flash("Проверь email и пароль (не менее 8 символов).","error")
  elif len(nickname)<3 or len(nickname)>24 or not all(ch.isalnum() or ch in "_-" for ch in nickname):
   flash("Ник должен содержать 3–24 символа: буквы, цифры, _ или -.","error")
  elif User.query.filter(func.lower(User.nickname)==nickname.lower()).first():
   flash("Этот ник уже занят. Выбери другой.","error")
  elif pw != confirm_pw:
   flash("Пароли не совпадают. Проверь оба поля.","error")
  elif User.query.filter(func.lower(User.email)==email).first():
   flash("Аккаунт с таким email уже зарегистрирован. Войди в аккаунт.","error")
  elif not os.getenv("RESEND_API_KEY") or not os.getenv("RESEND_FROM_EMAIL"):
   flash("Регистрация временно недоступна: администратор не настроил отправку email-кодов.","error")
  else:
   code="".join(secrets.choice(string.digits) for _ in range(6))
   pending=EmailVerification.query.filter_by(email=email).order_by(EmailVerification.created_at.desc()).first()
   if pending and pending.created_at > datetime.utcnow()-timedelta(seconds=60):
    flash("Подожди минуту перед повторной отправкой кода.","error")
    return render_template("auth.html",mode="register")
   try:
    resp=requests.post("https://api.resend.com/emails",
      headers={"Authorization":"Bearer "+os.getenv("RESEND_API_KEY"),"Content-Type":"application/json"},
      json={"from":os.getenv("RESEND_FROM_EMAIL"),"to":[email],"subject":"Код подтверждения FlankVPN",
            "html":f"<div style='font-family:Arial,sans-serif'><h2>FlankVPN</h2><p>Твой код подтверждения:</p><p style='font-size:32px;font-weight:bold;letter-spacing:8px'>{code}</p><p>Код действует 10 минут. Если ты не регистрировался, проигнорируй письмо.</p></div>"},
      timeout=15)
    resp.raise_for_status()
    if pending:
     pending.nickname=nickname; pending.password_hash=generate_password_hash(pw); pending.code_hash=generate_password_hash(code)
     pending.expires_at=datetime.utcnow()+timedelta(minutes=10); pending.attempts=0; pending.created_at=datetime.utcnow()
    else:
     pending=EmailVerification(email=email,nickname=nickname,password_hash=generate_password_hash(pw),
       code_hash=generate_password_hash(code),expires_at=datetime.utcnow()+timedelta(minutes=10))
     db.session.add(pending)
    reminder=db.session.get(RegistrationReminder,email)
    if request.form.get("registration_reminder")=="yes":
     if not reminder:
      db.session.add(RegistrationReminder(email=email,due_at=datetime.utcnow()+timedelta(minutes=30)))
     elif not reminder.sent_at:
      reminder.due_at=datetime.utcnow()+timedelta(minutes=30)
    elif reminder and not reminder.sent_at:
     db.session.delete(reminder)
    db.session.commit()
    session["verify_email"]=email
    flash("Код отправлен на email. Проверь также папку «Спам».","success")
    return redirect(url_for("verify_email"))
   except Exception:
    app.logger.exception("Could not send registration verification email")
    flash("Не удалось отправить письмо. Проверь настройки Resend и попробуй позже.","error")
 return render_template("auth.html",mode="register")

@app.route("/verify-email",methods=["GET","POST"])
@limiter.limit("6 per minute",methods=["POST"])
def verify_email():
 email=session.get("verify_email")
 if not email: return redirect(url_for("register"))
 pending=EmailVerification.query.filter_by(email=email).order_by(EmailVerification.created_at.desc()).first()
 if not pending: session.pop("verify_email",None); return redirect(url_for("register"))
 if request.method=="POST":
  code=request.form.get("code","").strip()
  if datetime.utcnow()>pending.expires_at:
   db.session.delete(pending); db.session.commit(); session.pop("verify_email",None)
   flash("Код истёк. Зарегистрируйся ещё раз, чтобы получить новый.","error")
   return redirect(url_for("register"))
  if pending.attempts>=5:
   flash("Слишком много попыток. Начни регистрацию заново.","error")
   return redirect(url_for("register"))
  pending.attempts+=1
  if check_password_hash(pending.code_hash,code):
   if User.query.filter((func.lower(User.nickname)==pending.nickname.lower())|(func.lower(User.email)==pending.email.lower())).first():
    db.session.delete(pending); db.session.commit(); session.pop("verify_email",None)
    flash("Этот ник или email уже зарегистрирован. Войди в аккаунт.","error")
    return redirect(url_for("login"))
   referrer_id=session.get("referral_referrer_id")
   referrer=db.session.get(User,referrer_id) if referrer_id else None
   if not referrer or referrer.email.lower()==pending.email.lower(): referrer=None
   user=User(nickname=pending.nickname,email=pending.email,password_hash=pending.password_hash,
    referred_by_user_id=referrer.id if referrer else None)
   db.session.add(user); db.session.flush()
   ensure_referral_code(user)
   db.session.delete(pending); db.session.commit(); session.pop("verify_email",None); session.pop("referral_referrer_id",None); login_user(user)
   funnel_mark("registered",user_id=user.id)
   notify_admin_email("Новая регистрация",f"Аккаунт #{user.id}. Email: {user.email}","registration-"+str(user.id))
   send_welcome_email(user)
   flash("Аккаунт создан. Доступен один бесплатный день.","success")
   return redirect(url_for("dashboard"))
  db.session.commit(); flash("Неверный код. Проверь письмо и попробуй ещё раз.","error")
 return render_template("verify.html",email=email)
def apple_client_secret():
 team=os.getenv("APPLE_TEAM_ID","").strip()
 key_id=os.getenv("APPLE_KEY_ID","").strip()
 client_id=os.getenv("APPLE_CLIENT_ID","").strip()
 private_key=os.getenv("APPLE_PRIVATE_KEY","").replace(chr(92)+"n",chr(10)).strip()
 if not all((team,key_id,client_id,private_key)):
  raise RuntimeError("Apple Sign-In is not configured.")
 now=int(datetime.utcnow().timestamp())
 return jwt.encode({"iss":team,"iat":now,"exp":now+3000,"aud":"https://appleid.apple.com","sub":client_id},private_key,algorithm="ES256",headers={"kid":key_id})

def register_apple_client():
 client_id=os.getenv("APPLE_CLIENT_ID","").strip()
 oauth.register(name="apple",overwrite=True,client_id=client_id,client_secret=apple_client_secret(),
  server_metadata_url="https://appleid.apple.com/.well-known/openid-configuration",
  client_kwargs={"scope":"openid email","token_endpoint_auth_method":"client_secret_post"})
 return oauth.create_client("apple")

def create_social_account(email, provider_sub, provider):
 email=(email or "").strip().lower()
 if not email or "@" not in email:
  raise ValueError("Провайдер не передал подтверждённый email. Попробуй обычную регистрацию.")
 existing=User.query.filter(func.lower(User.email)==email).first()
 if existing:
  if provider=="google":
   if existing.google_sub and existing.google_sub!=provider_sub:
    raise ValueError("Этот Google-аккаунт уже привязан к другому пользователю.")
   existing.google_sub=provider_sub
  else:
   if existing.apple_sub and existing.apple_sub!=provider_sub:
    raise ValueError("Этот Apple-аккаунт уже привязан к другому пользователю.")
   existing.apple_sub=provider_sub
  db.session.commit()
  return existing,False
 base="".join(ch for ch in email.split("@")[0].lower() if ch.isalnum() or ch in "_-")[:28].strip("_-") or "user"
 nickname=base
 while User.query.filter(func.lower(User.nickname)==nickname.lower()).first():
  nickname=(base[:24]+"_"+secrets.token_hex(2))
 referrer_id=session.get("referral_referrer_id")
 referrer=db.session.get(User,referrer_id) if referrer_id else None
 if not referrer or referrer.email.lower()==email: referrer=None
 user=User(nickname=nickname,email=email,password_hash=generate_password_hash(secrets.token_urlsafe(32)),
  google_sub=provider_sub if provider=="google" else None,apple_sub=provider_sub if provider=="apple" else None,
  referred_by_user_id=referrer.id if referrer else None)
 db.session.add(user)
 try:
  db.session.flush()
  ensure_referral_code(user)
  db.session.commit()
 except Exception:
  db.session.rollback()
  raise
 notify_admin_email("Новая регистрация",f"Аккаунт #{user.id}. Email: {user.email}","registration-"+str(user.id))
 send_welcome_email(user)
 return user,True

def finish_social_login(provider, claims):
 subject=str(claims.get("sub") or "").strip()
 email=str(claims.get("email") or "").strip().lower()
 verified=claims.get("email_verified",False)
 if isinstance(verified,str): verified=verified.lower()=="true"
 if not subject:
  flash("Провайдер не подтвердил аккаунт. Попробуй ещё раз.","error")
  return redirect(url_for("login"))
 column=User.google_sub if provider=="google" else User.apple_sub
 user=User.query.filter(column==subject).first()
 created=False
 if user is None:
  if not email or not verified:
   flash("Не удалось подтвердить email. Попробуй обычную регистрацию.","error")
   return redirect(url_for("login"))
  try:
   user,created=create_social_account(email,subject,provider)
  except ValueError as exc:
   flash(str(exc),"error")
   return redirect(url_for("login"))
  except Exception:
   db.session.rollback()
   app.logger.exception("Social account creation failed for %s",provider)
   flash("Не удалось создать аккаунт. Попробуй позже.","error")
   return redirect(url_for("login"))
 login_user(user)
 if created:
  funnel_mark("registered",user_id=user.id)
  if Order.query.filter_by(user_id=user.id,tariff_key="trial",status="active").first(): funnel_mark("trial_active",user_id=user.id)
 session.pop("referral_referrer_id",None)
 flash("Аккаунт создан. Проверь личный кабинет и статус пробного доступа." if created else "Вход выполнен.","success")
 return redirect(url_for("dashboard"))

@app.route("/auth/google")
def google_login():
 if not os.getenv("GOOGLE_CLIENT_ID") or not os.getenv("GOOGLE_CLIENT_SECRET"):
  flash("Вход через Google пока не настроен администратором.","error")
  return redirect(url_for("login"))
 client=oauth.create_client("google")
 return client.authorize_redirect(url_for("google_callback",_external=True))

@app.route("/auth/google/callback")
def google_callback():
 try:
  client=oauth.create_client("google")
  token=client.authorize_access_token()
  claims=client.parse_id_token(token)
  return finish_social_login("google",claims)
 except Exception:
  app.logger.exception("Google OAuth callback failed")
  flash("Не удалось войти через Google. Попробуй ещё раз.","error")
  return redirect(url_for("login"))

@app.route("/auth/apple")
def apple_login():
 if not all(os.getenv(key) for key in ("APPLE_CLIENT_ID","APPLE_TEAM_ID","APPLE_KEY_ID","APPLE_PRIVATE_KEY")):
  flash("Вход через Apple пока не настроен администратором.","error")
  return redirect(url_for("login"))
 try:
  client=register_apple_client()
  return client.authorize_redirect(url_for("apple_callback",_external=True),response_mode="form_post")
 except Exception:
  app.logger.exception("Apple OAuth initialization failed")
  flash("Не удалось запустить вход через Apple. Проверь настройки сервиса.","error")
  return redirect(url_for("login"))

@app.route("/auth/apple/callback",methods=["GET","POST"])
@csrf.exempt
def apple_callback():
 try:
  client=register_apple_client()
  token=client.authorize_access_token()
  claims=client.parse_id_token(token)
  return finish_social_login("apple",claims)
 except Exception:
  app.logger.exception("Apple OAuth callback failed")
  flash("Не удалось войти через Apple. Проверь настройки сервиса и попробуй ещё раз.","error")
  return redirect(url_for("login"))

@app.route("/login",methods=["GET","POST"])
@limiter.limit("5 per minute",methods=["POST"])
def login():
 if current_user.is_authenticated:
  return redirect(url_for("dashboard"))
 if request.method=="POST":
  email=request.form.get("email","").strip().lower(); u=User.query.filter(func.lower(User.email)==email).first()
  if u and u.check_password(request.form.get("password","")): login_user(u); return redirect(url_for("dashboard"))
  flash("Неверный email или пароль.","error")
 return render_template("auth.html",mode="login")

@app.route("/telegram/sign-in",methods=["GET","POST"])
@limiter.limit("20 per minute")
def telegram_sign_in():
 if current_user.is_authenticated: return redirect(url_for("dashboard"))
 if request.method=="POST":
  token=session.get("tg_web_login")
  row=db.session.get(TelegramWebLogin,token) if token else None
  if row and row.user_id and not row.used and row.expires_at>datetime.utcnow():
   uid=row.user_id
   changed=TelegramWebLogin.query.filter_by(token=token,used=False,user_id=uid).filter(TelegramWebLogin.expires_at>datetime.utcnow()).update({"used":True})
   db.session.commit()
   if changed==1:
    user=db.session.get(User,uid)
    if user:
     session.pop("tg_web_login",None); login_user(user); return redirect(url_for("dashboard"))
  flash("Подтверди вход в Telegram. Если время истекло, начни заново.","error")
  return render_template("telegram_sign_in.html",token=token)
 token=secrets.token_urlsafe(24)
 db.session.add(TelegramWebLogin(token=token,expires_at=datetime.utcnow()+timedelta(minutes=5)))
 db.session.commit(); session["tg_web_login"]=token
 return render_template("telegram_sign_in.html",token=token)

@app.route("/forgot-password",methods=["GET","POST"])
@limiter.limit("3 per hour",methods=["POST"])
def forgot_password():
 if current_user.is_authenticated:
  return redirect(url_for("dashboard"))
 if request.method=="POST":
  email=(request.form.get("email") or "").strip().lower()
  user=User.query.filter(func.lower(User.email)==email).first() if email else None
  if user:
   api_key=os.getenv("RESEND_API_KEY","").strip()
   sender=os.getenv("RESEND_FROM_EMAIL","").strip()
   if api_key and sender:
    raw_token=secrets.token_urlsafe(32)
    reset=PasswordResetToken(user_id=user.id,token_hash=generate_password_hash(raw_token),expires_at=datetime.utcnow()+timedelta(minutes=30))
    db.session.add(reset); db.session.commit()
    reset_url=url_for("reset_password",token=raw_token,_external=True)
    try:
     response=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+api_key,"Content-Type":"application/json"},json={"from":sender,"to":[user.email],"subject":"Восстановление пароля FlankVPN","html":f'<div style="font-family:Arial,sans-serif;max-width:560px;margin:auto;padding:28px;color:#17243a"><h2>Сброс пароля FlankVPN</h2><p>Мы получили запрос на изменение пароля для аккаунта {escape(user.nickname)}.</p><p><a href="{escape(reset_url,quote=True)}">Изменить пароль</a></p><p>Ссылка действует 30 минут и используется один раз. Если это был не ты, проигнорируй письмо.</p></div>',"text":f"Измени пароль FlankVPN по ссылке (действует 30 минут): {reset_url}"},timeout=15)
     response.raise_for_status()
    except Exception:
     db.session.delete(reset); db.session.commit()
     app.logger.exception("Password reset email failed for user %s",user.id)
   else:
    app.logger.error("Password reset unavailable: missing Resend configuration.")
  flash("Если аккаунт с таким email существует, мы отправили ссылку для смены пароля. Проверь почту и папку «Спам».","success")
 return render_template("password_reset_request.html")

@app.route("/reset-password/<token>",methods=["GET","POST"])
@limiter.limit("5 per minute",methods=["POST"])
def reset_password(token):
 rows=PasswordResetToken.query.filter_by(used_at=None).order_by(PasswordResetToken.created_at.desc()).limit(20).all()
 reset=next((row for row in rows if row.expires_at>datetime.utcnow() and check_password_hash(row.token_hash,token)),None)
 if not reset:
  flash("Ссылка недействительна или истекла. Запроси восстановление пароля ещё раз.","error")
  return redirect(url_for("forgot_password"))
 if request.method=="POST":
  password=request.form.get("password") or ""
  confirm=request.form.get("confirm_password") or ""
  if len(password)<8:
   flash("Пароль должен содержать не менее 8 символов.","error")
  elif password!=confirm:
   flash("Пароли не совпадают.","error")
  else:
   user=db.session.get(User,reset.user_id)
   if not user:
    flash("Аккаунт не найден. Обратись в поддержку.","error")
    return redirect(url_for("login"))
   user.set_password(password)
   reset.used_at=datetime.utcnow()
   PasswordResetToken.query.filter(PasswordResetToken.user_id==user.id,PasswordResetToken.id!=reset.id,PasswordResetToken.used_at.is_(None)).update({PasswordResetToken.used_at:datetime.utcnow()},synchronize_session=False)
   db.session.commit()
   flash("Пароль изменён. Теперь войди с email и новым паролем.","success")
   return redirect(url_for("login"))
 return render_template("password_reset_form.html")

@app.route("/logout",methods=["POST"])
@login_required
def logout():
 logout_user(); session.pop("flankadmin",None); return redirect(url_for("index"))
@app.route("/settings",methods=["GET","POST"])
@login_required
def settings():
 if request.method=="POST":
  nickname=(request.form.get("nickname") or "").strip().lower(); email=(request.form.get("email") or "").strip().lower()
  current_password=request.form.get("current_password") or ""; new_password=request.form.get("new_password") or ""
  if not current_user.check_password(current_password): flash("Текущий пароль указан неверно.","error")
  elif not (3<=len(nickname)<=40) or "@" not in email or len(email)>160: flash("Проверь никнейм и email.","error")
  elif User.query.filter((func.lower(User.nickname)==nickname)&(User.id!=current_user.id)).first() or User.query.filter((func.lower(User.email)==email)&(User.id!=current_user.id)).first(): flash("Этот никнейм или email уже занят.","error")
  elif new_password and len(new_password)<8: flash("Новый пароль должен содержать не менее 8 символов.","error")
  else:
   current_user.nickname=nickname; current_user.email=email
   if new_password: current_user.set_password(new_password)
   db.session.commit(); flash("Настройки аккаунта сохранены.","success"); return redirect(url_for("settings"))
 return render_template("settings.html")
@app.route("/r/<code>")
def referral_landing(code):
 referrer=User.query.filter_by(referral_code=code.strip().upper()).first()
 if not referrer:
  flash("Реферальная ссылка недействительна.","error")
  return redirect(url_for("register"))
 if current_user.is_authenticated:
  flash("Это твоя собственная ссылка." if current_user.id==referrer.id else "Выйди из аккаунта, чтобы зарегистрироваться по приглашению.","info")
  return redirect(url_for("dashboard"))
 session["referral_referrer_id"]=referrer.id
 return redirect(url_for("register"))

@app.route("/reviews",methods=["GET","POST"])
def reviews():
 if request.method=="POST":
  if not current_user.is_authenticated: return redirect(url_for("login"))
  try: rating=int(request.form.get("rating","0"))
  except ValueError: rating=0
  error=save_customer_review(current_user,rating,(request.form.get("body") or "").strip())
  flash(error or "Спасибо! Отзыв отправлен на модерацию.","error" if error else "success")
  return redirect(url_for("reviews"))
 rows=CustomerReview.query.filter_by(approved=True).order_by(CustomerReview.created_at.desc()).limit(100).all()
 own=db.session.get(CustomerReview,current_user.id) if current_user.is_authenticated else None
 pending=CustomerReview.query.order_by(CustomerReview.created_at.desc()).limit(100).all() if is_admin() else []
 return render_template("reviews.html",reviews=rows,own=own,pending=pending,admin=is_admin())

@app.route("/admin/reviews/<int:uid>",methods=["POST"])
def moderate_review(uid):
 if not is_admin(): abort(403)
 row=db.session.get(CustomerReview,uid)
 if row:
  if request.form.get("action")=="approve": row.approved=True
  elif request.form.get("action")=="hide": row.approved=False
  else: abort(400)
  db.session.commit()
 return redirect(url_for("reviews"))

@app.route("/referrals")
@login_required
def referrals():
 code=ensure_referral_code(current_user)
 invited=User.query.filter_by(referred_by_user_id=current_user.id).count()
 rewarded=ReferralReward.query.filter_by(referrer_id=current_user.id,status="applied").count()
 return render_template("referrals.html",referral_url="https://flankvpn.ru/r/"+code,invited=invited,rewarded=rewarded)

@app.route("/dashboard")
@login_required
def dashboard():
 if session.pop("telegram_link_after_login",False): return redirect(url_for("telegram_link_code"))
 orders=Order.query.filter_by(user_id=current_user.id).order_by(Order.created_at.desc()).all()
 trial_activated=any(o.tariff_key=="trial" and o.status=="active" for o in orders)
 latest_subscription=next((o for o in orders if o.status=="active" and o.subscription_url),None)
 expiry=current_user.subscription_expires_at
 # Repair legacy accounts where the order is active but the account expiry was not saved.
 if not expiry and latest_subscription:
  tariff=TARIFFS.get(latest_subscription.tariff_key,{})
  duration=int(latest_subscription.requested_days or (10 if latest_subscription.tariff_key=="trial" and latest_subscription.amount>0 else tariff.get("days",int(tariff.get("months",0))*30) or 0))
  if duration>0:
   expiry=latest_subscription.created_at+timedelta(days=duration)
   current_user.subscription_expires_at=expiry
   db.session.commit()
 now=datetime.utcnow()
 subscription_active=bool(expiry and expiry>now)
 subscription_days_left=max(0,int((expiry-now).total_seconds()/86400+0.999999)) if expiry else 0
 show_connect_guide=bool(session.pop("show_connect_guide",False)) and subscription_active
 return render_template("dashboard.html",orders=orders,trial_activated=trial_activated,show_connect_guide=show_connect_guide,subscription_active=subscription_active,subscription_expiry=expiry,subscription_days_left=subscription_days_left,latest_subscription=latest_subscription)

@app.route("/telegram/link-code")
@limiter.limit("5 per minute")
def telegram_link_code():
 if not current_user.is_authenticated:
  session["telegram_link_after_login"]=True
  return redirect(url_for("login"))
 code="".join(secrets.choice(string.ascii_uppercase+string.digits) for _ in range(8))
 TelegramLinkCode.query.filter_by(user_id=current_user.id,used=False).delete()
 db.session.add(TelegramLinkCode(user_id=current_user.id,code=code,expires_at=datetime.utcnow()+timedelta(minutes=10)))
 db.session.commit()
 bot_name=os.getenv("TELEGRAM_BOT_USERNAME","flankvpn_bot").strip().lstrip("@") or "flankvpn_bot"
 bot_link="https://t.me/"+bot_name+"?start=link_"+code
 return (f"<h1>Привязка Telegram — FlankVPN</h1><p>Твой одноразовый код: <strong style='font-size:28px'>{code}</strong></p><p>Код действует 10 минут. В Telegram отправь боту команду <code>/link {code}</code>.</p><p>Не пересылай код другим людям.</p><p><a href='{bot_link}'>Открыть Telegram-бота</a></p><p><a href='/dashboard'>Вернуться в кабинет</a></p>",200,{"Content-Type":"text/html; charset=utf-8"})

@app.route("/admin/telegram-health")
def admin_telegram_health():
 if not is_admin(): return redirect(url_for("admin_login"))
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 secret=os.getenv("TELEGRAM_WEBHOOK_SECRET","").strip()
 if not token or not secret: return {"configured":False},503
 try:
  response=requests.get("https://api.telegram.org/bot"+token+"/getWebhookInfo",timeout=(3,8))
  data=response.json()
  if not data.get("ok"): return {"telegram_api_ok":False,"http_status":response.status_code},502
  info=data.get("result") or {}
  parsed=urllib.parse.urlsplit(info.get("url") or "")
  return {"telegram_api_ok":True,"webhook_registered":bool(info.get("url")),"webhook_host":parsed.hostname,"webhook_path_matches":parsed.path=="/telegram/webhook/"+secret,"pending_updates":info.get("pending_update_count"),"last_error_date":info.get("last_error_date"),"last_error_message":str(info.get("last_error_message") or "").replace(token,"[redacted]").replace(secret,"[redacted]"),"allowed_updates":info.get("allowed_updates")}
 except Exception as exc:
  return {"telegram_api_ok":False,"error_type":type(exc).__name__},502

from threading import BoundedSemaphore
_telegram_visit_slots=BoundedSemaphore(2)

@app.route("/telegram/webhook/<secret>",methods=["POST"])
@csrf.exempt
def telegram_webhook(secret):
 if os.getenv("TELEGRAM_MODE","polling")=="polling": return {"ok":True}
 expected=os.getenv("TELEGRAM_WEBHOOK_SECRET","").strip()
 if not expected or not secrets.compare_digest(secret,expected):
  abort(404)
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 if not token:
  app.logger.error("Telegram webhook called but TELEGRAM_BOT_TOKEN is missing")
  return {"ok":False},503
 return process_telegram_update(request.get_json(silent=True) or {},token)

def flank_bot_banner(kind):
 from pathlib import Path
 prefixes={"main":"8BFAEFD3-51A3-448B-A7F1-074794B3985A","activation":"CF765274-298D-462D-A9B0-D0A089C5087B","help":"BFF9C948-C2A5-434D-ADD3-A441018E974D","tariffs":"19BABF4E-1843-4A53-9BB4-F353DE279CD3","support":"AFABE205-2FF0-4F07-B661-BDE8F8B1D7C2"}
 prefix=prefixes.get(kind)
 if prefix:
  try:
   matches=[p for p in (Path(app.root_path)/"static").iterdir() if p.is_file() and p.suffix.lower()==".png" and p.stem.upper()==prefix]
   if len(matches)==1:
    with matches[0].open("rb") as source:
     image_bytes=source.read(10*1024*1024+1)
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n") and len(image_bytes)<=10*1024*1024:
     return image_bytes
  except OSError:
   pass
 from PIL import Image,ImageDraw,ImageFont
 styles={
  "main":("Главное меню","Твой интернет. Твои правила.","#8e89ff"),
  "activation":("Подписка активна","Твой доступ готов к подключению.","#64dfb2"),
  "help":("Подключение","Выбери устройство — мы поможем.","#8e89ff"),
  "tariffs":("Выбери подписку","Удобный срок для тебя.","#8e89ff"),
  "support":("Поддержка","Мы на связи и поможем.","#8e89ff")}
 title,subtitle,accent=styles[kind]
 image=Image.new("RGB",(960,400),"#10111e")
 draw=ImageDraw.Draw(image)
 for y in range(400):
  c=(13+y//25,14+y//20,25+y//11)
  draw.line((0,y,960,y),fill=c)
 draw.rounded_rectangle((36,32,924,368),radius=30,outline="#44445c",width=2)
 draw.ellipse((775,95,891,211),outline=accent,width=3)
 draw.arc((790,110,876,196),35,300,fill=accent,width=8)
 draw.line((833,126,833,158),fill=accent,width=8)
 def font(size,bold=False):
  name="DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
  try: return ImageFont.truetype(name,size)
  except OSError: return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/"+name,size)
 draw.text((69,69),"FLANKVPN",font=font(25,True),fill=accent)
 draw.text((69,146),title,font=font(57,True),fill="#ffffff")
 draw.text((73,230),subtitle,font=font(28),fill="#b9bbcc")
 draw.rounded_rectangle((70,320,239,327),radius=3,fill=accent)
 out=io.BytesIO(); image.save(out,format="PNG"); return out.getvalue()

def process_telegram_update(update,token):
 join=update.get("chat_join_request")
 if join:
  invite=(join.get("invite_link") or {}).get("invite_link","")
  channel=os.getenv("STARS_CHANNEL_ID","").strip()
  chat_id=str((join.get("chat") or {}).get("id",""))
  tid=str((join.get("from") or {}).get("id",""))
  if tid.isdigit() and ((channel and chat_id==channel) or (not channel and invite=="https://t.me/+4VvUW3AZgpo4NTgy")):
   from sqlalchemy.exc import IntegrityError
   if not db.session.get(StarsChannelRequest,tid):
    db.session.add(StarsChannelRequest(telegram_id=tid))
    try: db.session.commit()
    except IntegrityError: db.session.rollback()
  return {"ok":True}
 import time
 received_at=time.monotonic()
 callback=update.get("callback_query") or {}
 message=update.get("message") or update.get("edited_message") or callback.get("message") or {}
 chat=message.get("chat") or {}
 chat_id=chat.get("id")
 from_user=callback.get("from") or message.get("from") or {}
 telegram_id=str(from_user.get("id",""))
 text_in=(message.get("text") or "").strip()
 callback_data=(callback.get("data") or "").strip()
 if not chat_id or not telegram_id or (not text_in and not callback_data):
  return {"ok":True}
 if chat.get("type")=="private" and telegram_id.isdigit():
  try:
   username=str(from_user.get("username") or "")
   username=username if username.isascii() and username.replace("_","").isalnum() and len(username)<=64 else None
   contact=db.session.get(TelegramContact,telegram_id)
   if not contact:
    db.session.add(TelegramContact(telegram_id=telegram_id,username=username))
    db.session.commit()
   elif contact.username!=username:
    contact.username=username
    db.session.commit()
  except Exception:
   db.session.rollback()
   app.logger.exception("Telegram contact update failed")
 if not callback and message.get("date"):
  app.logger.warning("Telegram inbound update=%s delivery_age=%.2fs",update.get("update_id"),max(0,time.time()-float(message["date"])))
 def answer_callback(text_out=""):
  callback_id=callback.get("id")
  if not callback_id: return
  try:
   requests.post("https://api.telegram.org/bot"+token+"/answerCallbackQuery",
    json={"callback_query_id":callback_id,"text":text_out[:180]},timeout=8).raise_for_status()
  except Exception:
   app.logger.exception("Telegram callback acknowledgement failed")
 previous_menu_id=message.get("message_id") if callback else None
 def remove_previous_menu():
  nonlocal previous_menu_id
  if not previous_menu_id: return
  try:
   response=requests.post("https://api.telegram.org/bot"+token+"/deleteMessage",json={"chat_id":chat_id,"message_id":previous_menu_id},timeout=(3,5))
   response.raise_for_status()
   if response.json().get("ok"): previous_menu_id=None
  except Exception:
   app.logger.warning("Telegram previous menu could not be deleted")
 def send(text_out,keyboard=True,inline=None,html=False,banner=None):
  payload={"chat_id":chat_id,"text":text_out,"disable_web_page_preview":True}
  if html: payload["parse_mode"]="HTML"
  if inline is not None:
   inline=[list(row) for row in inline]
   if any(button.get("callback_data") in ("main_menu","my_subscription","show_tariffs") for row in inline for button in row) and not any(button.get("callback_data")=="invite_friend" for row in inline for button in row):
    inline.append([{"text":"🎁 +10 дней за друга","callback_data":"invite_friend"}])
   payload["reply_markup"]={"inline_keyboard":inline}
  elif keyboard:
   payload["reply_markup"]={"remove_keyboard":True}
  started=time.monotonic()
  if banner:
   try:
    import json
    photo_data={"chat_id":chat_id,"caption":text_out}
    if html: photo_data["parse_mode"]="HTML"
    if "reply_markup" in payload: photo_data["reply_markup"]=json.dumps(payload["reply_markup"],ensure_ascii=False)
    resp=requests.post("https://api.telegram.org/bot"+token+"/sendPhoto",data=photo_data,files={"photo":("flankvpn-"+banner+".png",flank_bot_banner(banner),"image/png")},timeout=(3,8))
    resp.raise_for_status()
    if not resp.json().get("ok"): raise RuntimeError("banner delivery failed")
    remove_previous_menu()
    return
   except Exception as exc:
    app.logger.warning("Telegram banner unavailable: %s",type(exc).__name__)
  try:
   resp=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",json=payload,timeout=(3,8))
   resp.raise_for_status()
   if not resp.json().get("ok"): raise RuntimeError("Telegram sendMessage returned ok=false")
   remove_previous_menu()
   app.logger.warning("Telegram reply update=%s processing=%.2fs api=%.2fs",update.get("update_id"),started-received_at,time.monotonic()-started)
  except Exception as exc:
   app.logger.warning("Telegram reply failed update=%s api=%.2fs error=%s",update.get("update_id"),time.monotonic()-started,type(exc).__name__)
 def main_buttons():
  return [[{"text":"🎁 Попробовать бесплатно (1 день)","callback_data":"claim_trial","style":"success"}],[{"text":"⭐ Розыгрыш 800 звёзд","callback_data":"stars_giveaway"}],[{"text":"💳 Купить подписку","callback_data":"show_tariffs"},{"text":"👤 Личный кабинет","callback_data":"my_subscription"}],[{"text":"📱 Мои устройства","callback_data":"my_devices"}],[{"text":"📖 Инструкция","callback_data":"connect_menu"},{"text":"⭐ Отзывы","callback_data":"reviews_menu"}],[{"text":"💬 Поддержка","callback_data":"support_info"}]]
 def back_buttons():
  return [[{"text":"👤 Личный кабинет","callback_data":"my_subscription"},{"text":"← Главное меню","callback_data":"main_menu"}]]
 def welcome_menu():
  import json
  caption="🐱 Добро пожаловать в FlankVPN!\n\n🌐 Интернет без ограничений.\n📱 До 3 устройств на подписку.\n💬 Поможем с подключением.\n\nПервый день бесплатно, без карты и регистрации по почте.\n\nВыбери действие:"
  buttons=[[{"text":"🎁 Попробовать бесплатно (1 день)","callback_data":"claim_trial","style":"success"}],[{"text":"⭐ Розыгрыш 800 звёзд","callback_data":"stars_giveaway"}],[{"text":"💳 Купить подписку","callback_data":"show_tariffs"},{"text":"👤 Личный кабинет","callback_data":"my_subscription"}],[{"text":"📱 Мои устройства","callback_data":"my_devices"}],[{"text":"📖 Инструкция","callback_data":"connect_menu"},{"text":"⭐ Отзывы","callback_data":"reviews_menu"}],[{"text":"💬 Поддержка","callback_data":"support_info"}]]
  buttons.append([{"text":"🎁 +10 дней за друга","callback_data":"invite_friend"}])
  send(caption,keyboard=False,inline=buttons,banner="main")
 def copy_buttons(order):
  link=str(order.subscription_url or "") if order else ""
  return [[{"text":"Скопировать ссылку","copy_text":{"text":link}}]] if 1<=len(link)<=256 else []
 def send_access(order,title):
  if not order or not order.subscription_url:
   send("Ссылка пока недоступна.",keyboard=False,inline=back_buttons()); return
  send("<b>"+escape(title)+"</b>\n\nНажми «Подключиться», выбери устройство и следуй инструкции. При продлении ссылка останется прежней.\n\n🔑 <b>Твой ключ (нажми, чтобы скопировать):</b>\n<code>"+escape(str(order.subscription_url))+"</code>",keyboard=False,inline=[[{"text":"🔗 Подключиться","callback_data":"connect_menu","style":"primary"},{"text":"QR-код","callback_data":"subscription_qr"}],[{"text":"📖 Инструкция","callback_data":"connect_menu"}],*copy_buttons(order),[{"text":"Продлить","callback_data":"show_tariffs"}],[{"text":"Мои устройства","callback_data":"my_devices"}],*back_buttons()],html=True,banner="activation")
 def show_tariffs():
  rows=[]
  for key in ("1","3","12"):
   tariff=TARIFFS[key]
   rows.append([{"text":f"{tariff['title']} — {tariff['price']} ₽","callback_data":"tariff:"+key}])
  rows.append([{"text":"← Главное меню","callback_data":"main_menu"}])
  send("Выбери тариф FlankVPN:",keyboard=False,inline=rows,banner="tariffs")
 def support_screen(topic=None):
  topics={
   "connect":("VPN не подключается","1. Проверь срок подписки.\n2. Обнови подписку в VPN-клиенте.\n3. Попробуй другой сервер и переключись между Wi-Fi и мобильным интернетом.\n4. Выключи другие VPN и перезапусти приложение.",[{"text":"Моя подписка","callback_data":"my_subscription"},{"text":"Инструкция","callback_data":"connect_menu"}]),
   "import":("Не получается добавить ссылку","1. Открой «Личный кабинет» и скопируй свою ссылку целиком.\n2. Установи совместимый клиент из инструкции.\n3. Выбери добавление подписки по URL.\n4. Вставь ссылку и обнови список серверов.\nНе покупай отдельную подписку внутри VPN-клиента.",[{"text":"Выбрать устройство","callback_data":"connect_menu"},{"text":"Моя подписка","callback_data":"my_subscription"}]),
   "speed":("Медленно работает интернет","1. Проверь скорость без VPN.\n2. Попробуй другой сервер.\n3. Переключись между мобильным интернетом и Wi-Fi.\n4. Обнови список серверов и переподключись.",[{"text":"Моя подписка","callback_data":"my_subscription"}]),
   "payment":("Оплатил, но подписки нет","1. Открой «Личный кабинет».\n2. Если есть ожидающий заказ, нажми «Проверить оплату».\n3. Если деньги списались, не оплачивай повторно.\nПри обращении укажи номер заказа или время и сумму платежа. Не отправляй данные карты.",[{"text":"Моя подписка","callback_data":"my_subscription"}]),
   "renew":("Продление или окончание подписки","1. Открой «Личный кабинет» и проверь остаток срока.\n2. Нажми «Продлить» и выбери тариф.\n3. После оплаты обнови подписку в приложении. Прежняя ссылка должна сохраниться.",[{"text":"Моя подписка","callback_data":"my_subscription"},{"text":"Продлить","callback_data":"show_tariffs"}]),
   "devices":("Лимит устройств","1. Открой «Мои устройства».\n2. Проверь список устройств.\n3. При необходимости сбрось привязки и заново обнови подписку на нужных устройствах.\nСрок подписки при сбросе не меняется.",[{"text":"Мои устройства","callback_data":"my_devices"}]),
   "account":("Проблемы с аккаунтом","Если оформлял VPN в Telegram, используй тот же аккаунт Telegram. Если оформлял по почте, войди с тем же email на сайте. Для восстановления пароля используй «Забыли пароль?». Не передавай пароль, коды входа и ключ VPN.",[{"text":"Войти на сайте","url":"https://flankvpn.ru/login"}]),
   "other":("Другой вопрос","Опиши проблему, укажи устройство и приложение. Если есть ошибка, приложи скриншот без личной ссылки VPN, пароля и кодов входа.",[])
  }
  contact=[{"text":"💬 Всё ещё нужна помощь?","url":"https://t.me/Nefother"}]
  if topic is None:
   rows=[[{"text":title,"callback_data":"support:"+key}] for key,(title,_,__) in topics.items()]
   send("💬 Поддержка FlankVPN\n\nВыбери тему — покажем инструкцию. Если она не поможет, можно написать напрямую в поддержку.",keyboard=False,inline=rows+[contact,[{"text":"← Главное меню","callback_data":"main_menu"}]],banner="support")
   return
  if topic not in topics: return support_screen()
  title,body,actions=topics[topic]
  rows=[[button] for button in actions]
  send("<b>"+escape(title)+"</b>\n\n"+escape(body)+"\n\nНе помогло? Нажми кнопку ниже, чтобы написать нам лично.",keyboard=False,inline=rows+[contact,[{"text":"← Все темы","callback_data":"support_info"}],[{"text":"Главное меню","callback_data":"main_menu"}]],html=True,banner="support")
 def bot_promo(code,user):
  promo=PromoCode.query.filter_by(code=code,active=True).first() if code else None
  if not promo or (promo.expires_at and promo.expires_at<datetime.utcnow()): return None
  if promo.usage_limit is not None and PromoCodeRedemption.query.filter_by(promo_code_id=promo.id).count()>=promo.usage_limit: return None
  if PromoCodeRedemption.query.filter_by(promo_code_id=promo.id,user_id=user.id).first(): return None
  if not 1<=promo.discount_percent<=90: return None
  return promo
 def show_payment_methods(key,promo=None):
  tariff=TARIFFS.get(key)
  if not tariff or key not in ("1","3","12"):
   send("Неизвестный тариф. Открой раздел «Тарифы» ещё раз.")
   return
  amount=int(round(tariff["price"]*(100-promo.discount_percent)/100)) if promo else tariff["price"]
  discount_text=f"\nПромокод: {promo.code} (-{promo.discount_percent}%)" if promo else ""
  send(f"Тариф: {tariff['title']}\nСтоимость: {amount} ₽{discount_text}\n\nОплата проходит через СБП. Нажми кнопку, чтобы перейти к оплате:",keyboard=False,
   inline=[[{"text":"Оплатить","callback_data":f"buy:{key}:sbp"}],
           [{"text":"🎁 Ввести промокод","callback_data":"promo:"+key}],
           [{"text":"⬅️ К тарифам","callback_data":"show_tariffs"}]])
 cmd=text_in.split(maxsplit=1)[0].lower() if text_in else ""
 arg=text_in.split(maxsplit=1)[1].strip() if len(text_in.split(maxsplit=1))>1 else ""
 if chat.get("type")!="private" or from_user.get("is_bot"): return {"ok":True}
 def record_bot_visit():
  try:
   if not db.session.get(BotVisitor,telegram_id):
    db.session.add(BotVisitor(telegram_id=telegram_id)); db.session.commit()
  except Exception:
   db.session.rollback()
   app.logger.exception("Could not record bot visitor")
 # Keep visitor tracking off the public menu response path.
 def track_public_visit():
  try:
   with app.app_context():
    if not db.session.get(BotVisitor,telegram_id):
     db.session.add(BotVisitor(telegram_id=telegram_id)); db.session.commit()
  except Exception:
   app.logger.warning("Telegram visitor tracking failed")
 if callback_data in ("stars_giveaway","stars_join") or (cmd=="/start" and arg=="stars800") or cmd=="/giveaway":
  contest=db.session.get(StarsContest,1)
  user=stars_user(telegram_id)
  entry=db.session.get(StarsEntry,telegram_id)
  if contest:
   send("Розыгрыш завершён. "+("Ты победил! Обратись в поддержку." if contest.winner==telegram_id else "Спасибо за участие!"),keyboard=False,inline=back_buttons())
  elif not stars_active(user):
   if callback_data=="stars_join":
    send("Для участия нужна действующая подписка FlankVPN. После её оформления вернись в розыгрыш и нажми «Я отправил заявку». Ждать одобрения заявки не нужно.",keyboard=False,inline=[[{"text":"Оформить подписку","callback_data":"show_tariffs"}],*back_buttons()])
    answer_callback(); return {"ok":True}
   send("⭐ Розыгрыш 800 Telegram Stars! Для участия нужна действующая подписка FlankVPN и заявка на вступление в наш Telegram-канал. Достаточно отправить заявку, ждать одобрения не нужно! Мы будем очень благодарны за поддержку! 🐱❤️",keyboard=False,inline=[[{"text":"Подписаться на канал","url":"https://t.me/+4VvUW3AZgpo4NTgy"}],[{"text":"Я отправил заявку","callback_data":"stars_join"}],[{"text":"Оформить подписку","callback_data":"show_tariffs"}],*back_buttons()])
  elif entry or StarsEntry.query.filter_by(user_id=user.id).first():
   send("Ты уже участвуешь в розыгрыше 800 звёзд! Сохраняй подписку активной до итогов.",keyboard=False,inline=back_buttons())
  elif callback_data=="stars_join":
   from sqlalchemy.exc import IntegrityError
   db.session.add(StarsEntry(telegram_id=telegram_id,user_id=user.id))
   try: db.session.commit()
   except IntegrityError: db.session.rollback()
   send("⭐ Ты участвуешь! Приз — 800 звёзд. Подписка должна быть активна до итогов.",keyboard=False,inline=back_buttons())
  else:
   send("⭐ РОЗЫГРЫШ 800 TELEGRAM STARS\n\n1. Иметь действующую подписку FlankVPN на момент участия и итогов.\n2. Отправить заявку на вступление в наш Telegram-канал.\n\nДостаточно просто отправить заявку, ждать её одобрения не нужно!\n\nМы будем очень благодарны за вашу поддержку нашего проекта! 🐱❤️\n\nВсем удачи!",keyboard=False,inline=[[{"text":"Подписаться на канал","url":"https://t.me/+4VvUW3AZgpo4NTgy"}],[{"text":"Я отправил заявку","callback_data":"stars_join"}],*back_buttons()])
  answer_callback(); return {"ok":True}
 # Static informational screens never require a database or provider request.
 if callback_data=="support_info" or callback_data.startswith("support:") or text_in in ("💬 Поддержка","/support"):
  if callback_data: answer_callback()
  support_screen(callback_data.split(":",1)[1] if callback_data.startswith("support:") else None)
  return {"ok":True}
 if callback_data=="account_auth":
  send("Доступ привязан к Telegram. Регистрация не нужна.",keyboard=False,inline=back_buttons())
  answer_callback()
  return {"ok":True}
 # Render public menus before database work or payment/provider requests.
 if (cmd=="/start" and not arg.startswith(("web_","link_","payment_","ref_","stars800"))) or text_in=="🏠 Главное меню" or callback_data=="main_menu":
  welcome_menu()
  if callback_data: answer_callback()
  else:
   from threading import Thread
   if _telegram_visit_slots.acquire(blocking=False):
    def track_and_release():
     try: track_public_visit()
     finally: _telegram_visit_slots.release()
    Thread(target=track_and_release,daemon=True).start()
  return {"ok":True}
 if callback_data=="about_vpn":
  send("🎁 1 день бесплатно!\n\n∞ Безлимитный трафик.\n📱 До 3 устройств.\nПодключение через 4net Proxy / OneXray (iPhone) или v2RayTun (Android / Windows).",keyboard=False,inline=[[{"text":"🔑 1 день бесплатно","callback_data":"claim_trial"}],[{"text":"💳 Купить подписку","callback_data":"show_tariffs"},{"text":"← Главное меню","callback_data":"main_menu"}]])
  answer_callback()
  return {"ok":True}
 if callback_data=="show_tariffs" or text_in in ("🌐 Тарифы","/tariffs"):
  show_tariffs()
  if callback_data: answer_callback()
  return {"ok":True}
 if callback_data.startswith("tariff:"):
  key=callback_data.split(":",1)[1]
  show_payment_methods(key)
  answer_callback()
  return {"ok":True}
 record_bot_visit()
 def bot_user(create=False):
  linked=TelegramAccount.query.filter_by(telegram_id=telegram_id).first()
  if linked:
   return db.session.get(User,linked.user_id)
  email="telegram_"+telegram_id+"@telegram.flankvpn.local"
  user=User.query.filter_by(email=email).first()
  if not user and create:
   nick=("tg_"+telegram_id[-30:])[:40]
   if User.query.filter_by(nickname=nick).first(): nick=("tg_"+telegram_id[-20:]+"_"+secrets.token_hex(3))[:40]
   user=User(nickname=nick,email=email,password_hash=generate_password_hash(secrets.token_urlsafe(32)))
   db.session.add(user); db.session.flush()
  return user
 if cmd=="/start" and arg.startswith("ref_"):
  code=arg[4:].strip().upper()
  referrer=User.query.filter_by(referral_code=code).first()
  existing=bot_user()
  if not referrer or (existing and existing.id==referrer.id):
   send("Приглашение недействительно или это твоя собственная ссылка.",keyboard=False,inline=main_buttons())
   return {"ok":True}
  if not existing:
   invited=bot_user(True)
   if invited.id!=referrer.id: invited.referred_by_user_id=referrer.id
   db.session.commit()
   send("Ты пришёл по приглашению! Выбери тариф. После первой оплаты обычной подписки твой друг получит 10 дней VPN.",keyboard=False,inline=main_buttons())
  else:
   send("Приглашения действуют для новых аккаунтов.",keyboard=False,inline=main_buttons())
  return {"ok":True}
 if callback_data=="reviews_menu" or cmd=="/reviews":
  rows=CustomerReview.query.filter_by(approved=True).order_by(CustomerReview.created_at.desc()).limit(4).all()
  message="⭐ Отзывы о FlankVPN"
  for row in rows: message+="\n\n"+("★"*row.rating)+("☆"*(5-row.rating))+"\n"+row.body[:350]
  if not rows: message+="\n\nОпубликованных отзывов пока нет."
  message+="\n\nЧтобы оставить или обновить отзыв, отправь:\n/review 5 Твой отзыв"
  send(message,keyboard=False,inline=[[{"text":"Все отзывы","url":"https://flankvpn.ru/reviews"}],*back_buttons()])
  answer_callback(); return {"ok":True}
 if cmd=="/review":
  parts=arg.split(maxsplit=1)
  try: rating=int(parts[0])
  except (ValueError,IndexError): rating=0
  error=save_customer_review(bot_user(),rating,parts[1].strip() if len(parts)>1 else "")
  send(error or "Спасибо! Отзыв отправлен на модерацию.",keyboard=False,inline=back_buttons())
  return {"ok":True}
 if callback_data=="invite_friend" or cmd=="/invite":
  user=bot_user(True)
  code=ensure_referral_code(user)
  url="https://t.me/flankvpn_bot?start=ref_"+code
  invited=User.query.filter_by(referred_by_user_id=user.id).count()
  rewards=ReferralReward.query.filter_by(referrer_id=user.id,status="applied").all()
  total=sum(int(reward.days or 0) for reward in rewards)
  share="https://t.me/share/url?"+urllib.parse.urlencode({"url":url,"text":"Попробуй FlankVPN!"})
  send("🎁 +10 дней за друга\n\nПригласи нового пользователя. После его первой успешной оплаты обычного тарифа и активации VPN получишь 10 дополнительных дней к своей подписке. Для начисления нужна ранее созданная VPN-подписка.\n\nТвоя ссылка:\n"+url+f"\n\nПриглашено: {invited}\nНачислено дней: {total}",keyboard=False,inline=[[{"text":"Поделиться ссылкой","url":share}],*back_buttons()])
  answer_callback()
  return {"ok":True}
 if cmd=="/start" and arg.startswith("web_"):
  challenge=arg[4:]
  row=db.session.get(TelegramWebLogin,challenge)
  if not row or row.used or row.user_id or row.expires_at<=datetime.utcnow():
   send("Запрос входа недействителен. Начни заново на сайте."); return {"ok":True}
  send("Подтверди вход на сайт FlankVPN только если ты сам открыл страницу входа.",keyboard=False,inline=[[{"text":"Подтвердить вход","callback_data":"web_login:"+challenge}]])
  return {"ok":True}
 if callback_data.startswith("web_login:"):
  challenge=callback_data.split(":",1)[1]
  row=db.session.get(TelegramWebLogin,challenge)
  if not row or row.used or row.user_id or row.expires_at<=datetime.utcnow():
   answer_callback("Запрос истёк или уже подтверждён."); return {"ok":True}
  user=bot_user(True)
  changed=TelegramWebLogin.query.filter_by(token=challenge,used=False,user_id=None).filter(TelegramWebLogin.expires_at>datetime.utcnow()).update({"user_id":user.id})
  if changed==1:
   db.session.commit(); answer_callback("Вход подтверждён"); send("Вход подтверждён. Вернись в браузер и нажми «Завершить вход».")
  else:
   db.session.rollback(); answer_callback("Запрос уже обработан.")
  return {"ok":True}
 if cmd in ("/register","/login","/account") or callback_data in ("email_account","email_login","email_register"):
  linked=TelegramAccount.query.filter_by(telegram_id=telegram_id).first()
  if linked:
   user=db.session.get(User,linked.user_id)
   if user and not user.email.endswith("@telegram.flankvpn.local"):
    send("👤 Аккаунт FlankVPN\nEmail: "+user.email+"\nСайт и бот используют один аккаунт.",keyboard=False,inline=back_buttons())
    answer_callback()
    return {"ok":True}
  mode="register" if cmd=="/register" or callback_data=="email_register" else "login"
  send("Войди или зарегистрируйся по email и паролю на защищённой странице FlankVPN. После входа открой привязку Telegram и отправь боту одноразовый код. Пароль в чат отправлять не нужно.",keyboard=False,inline=[[{"text":"Войти по email","url":"https://flankvpn.ru/login"},{"text":"Регистрация","url":"https://flankvpn.ru/register"}],[{"text":"Привязать аккаунт","url":"https://flankvpn.ru/telegram/link-code"}],*back_buttons()])
  answer_callback()
  return {"ok":True}
 if cmd=="/link" or (cmd=="/start" and arg.startswith("link_")):
  code=(arg[5:] if cmd=="/start" else arg).strip().upper()
  if len(code)!=8 or any(ch not in string.ascii_uppercase+string.digits for ch in code):
   send("Открой привязку аккаунта на сайте и используй действующий код.",keyboard=False,inline=back_buttons())
   return {"ok":True}
  row=TelegramLinkCode.query.filter_by(code=code,used=False).filter(TelegramLinkCode.expires_at>datetime.utcnow()).first()
  if not row:
   send("Код недействителен или истёк.",keyboard=False,inline=back_buttons())
   return {"ok":True}
  user=db.session.get(User,row.user_id)
  existing=TelegramAccount.query.filter_by(telegram_id=telegram_id).first()
  other=TelegramAccount.query.filter_by(user_id=row.user_id).first()
  shadow=User.query.filter_by(email="telegram_"+telegram_id+"@telegram.flankvpn.local").first()
  if not user or user.email.endswith("@telegram.flankvpn.local") or (existing and existing.user_id!=row.user_id) or (other and other.telegram_id!=telegram_id):
   send("Нельзя привязать этот аккаунт автоматически. Обратись в поддержку.",keyboard=False,inline=back_buttons())
   return {"ok":True}
  if shadow and shadow.id!=user.id and (shadow.h1_client_name or shadow.subscription_expires_at or Order.query.filter_by(user_id=shadow.id).first() or TrialClaim.query.filter_by(identity="user:"+str(shadow.id)).first()):
   send("У Telegram уже есть история подписок. Чтобы не потерять доступ, обратись в поддержку для объединения аккаунтов.",keyboard=False,inline=back_buttons())
   return {"ok":True}
  try:
   changed=TelegramLinkCode.query.filter_by(id=row.id,used=False).filter(TelegramLinkCode.expires_at>datetime.utcnow()).update({"used":True})
   if changed!=1:
    db.session.rollback()
    send("Код уже использован.")
    return {"ok":True}
   if not existing: db.session.add(TelegramAccount(telegram_id=telegram_id,user_id=user.id))
   db.session.commit()
   send("✅ Аккаунт привязан!\nТеперь сайт и бот используют одну подписку и общую историю заказов.",keyboard=False,inline=back_buttons())
  except Exception:
   db.session.rollback()
   send("Не удалось привязать аккаунт. Попробуй снова или обратись в поддержку.")
  return {"ok":True}
 if callback_data.startswith("check_payment:") or (cmd=="/start" and arg.startswith("payment_")):
  raw=callback_data.split(":",1)[1] if callback_data.startswith("check_payment:") else arg[8:]
  order=db.session.get(Order,int(raw)) if raw.isdigit() and len(raw)<=10 else None
  user=bot_user()
  if not order or not (order.telegram_id==telegram_id or (user and order.user_id==user.id)):
   send("Заказ не найден.",keyboard=False,inline=back_buttons())
   answer_callback()
   return {"ok":True}
  answer_callback("Проверяю оплату…")
  oid=order.id
  if order.yookassa_payment_id and order.status in ("awaiting_payment","awaiting_review"):
   try: process_yookassa_payment(order.yookassa_payment_id,pending_only=True)
   except Exception:
    db.session.rollback()
    app.logger.exception("Telegram payment check failed for order %s",oid)
  db.session.expire_all()
  order=db.session.get(Order,oid)
  if order.status=="active" and order.subscription_url:
   send_access(order,"✅ Оплата подтверждена. Подписка готова!")
  elif order.status=="error":
   send("Заказ требует проверки поддержки. Повторно оплачивать не нужно, если деньги списались.",keyboard=False,inline=back_buttons())
  else:
   send("Оплата ещё не подтверждена или подписка создаётся. Проверь ещё раз немного позже.",keyboard=False,inline=[[{"text":"Проверить оплату","callback_data":"check_payment:"+str(oid)}],*back_buttons()])
  return {"ok":True}
 if callback_data:
  answer_callback("Активирую бесплатный доступ…") if callback_data in ("claim_trial","buy:trial:sbp") else (answer_callback("Готовлю ссылку оплаты…") if callback_data.startswith("buy:") else answer_callback())
  if callback_data in ("claim_trial","buy:trial:sbp"):
   user=bot_user(True)
   if user.subscription_expires_at and user.subscription_expires_at>datetime.utcnow():
    order=Order.query.filter_by(user_id=user.id,status="active").filter(Order.subscription_url.isnot(None)).order_by(Order.id.desc()).first()
    send_access(order,"У тебя уже есть активная подписка.")
    return {"ok":True}
   order=activate_free_trial(user,telegram_id)
   if order and order.status=="active":
    send_access(order,"🎉 Пробный доступ активирован!\n24 часа бесплатно, без карты.")
   elif order:
    send("Не удалось активировать доступ. Напиши в поддержку — повторно оформлять пробный период не нужно.",keyboard=False,inline=back_buttons())
   else:
    send("Бесплатный день доступен только один раз новым пользователям.",keyboard=False,inline=[[{"text":"Купить подписку","callback_data":"show_tariffs"}],*back_buttons()])
  elif callback_data in ("connect_menu","connect_ios","connect_android","connect_windows","connect_mac","connect_tv","subscription_qr"):
   user=bot_user()
   order=Order.query.filter_by(user_id=user.id,status="active").filter(Order.subscription_url.isnot(None)).order_by(Order.id.desc()).first() if user and user.subscription_expires_at and user.subscription_expires_at>datetime.utcnow() else None
   if callback_data=="subscription_qr":
    if not order:
     send("Нет действующей подписки.",keyboard=False,inline=main_buttons())
     return {"ok":True}
    try:
     image=qrcode.make(order.subscription_url); out=io.BytesIO(); image.save(out,format="PNG")
     import json
     response=requests.post("https://api.telegram.org/bot"+token+"/sendPhoto",data={"chat_id":chat_id,"caption":"QR-код твоей подписки FlankVPN. Не передавай его посторонним.","reply_markup":json.dumps({"inline_keyboard":back_buttons()},ensure_ascii=False)},files={"photo":("flankvpn-qr.png",out.getvalue(),"image/png")},timeout=(3,10))
     response.raise_for_status()
     if not response.json().get("ok"): raise RuntimeError("QR delivery failed")
     remove_previous_menu()
    except Exception:
     send_access(order,"QR-код не отправился — используй ссылку.")
    return {"ok":True}
   link_text="\n\n🔑 <b>Твоя ссылка (нажми, чтобы скопировать):</b>\n<code>"+escape(order.subscription_url)+"</code>" if order else "\n\nСначала получи подписку в главном меню."
   if callback_data=="connect_menu":
    send("<b>📖 Инструкция по подключению</b>"+link_text+"\n\nВыбери своё устройство. Установи приложение, добавь ссылку подписки и подключись.",keyboard=False,inline=[[{"text":"Android","callback_data":"connect_android"},{"text":"iPhone / iPad","callback_data":"connect_ios"}],[{"text":"Windows","callback_data":"connect_windows"},{"text":"macOS","callback_data":"connect_mac"}],[{"text":"Android TV","callback_data":"connect_tv"}],*copy_buttons(order),[{"text":"Поддержка","callback_data":"support_info"}],*back_buttons()],html=True,banner="help")
   else:
    platforms={
     "connect_ios":("🍏 iPhone / iPad","Установи бесплатный клиент 4net Proxy или OneXray. Они принимают сторонние ссылки HTTPS и Xray JSON. NNN (только iPhone) и V2RC (с рекламой) — запасные варианты. Покупать VPN внутри приложения не нужно. Скопируй именно свою ссылку FlankVPN, выбери импорт подписки по URL, вставь её и обнови серверы.",[("4net Proxy — App Store","https://apps.apple.com/ru/app/id6813498672"),("OneXray — App Store","https://apps.apple.com/ru/app/onexray/id6745748773"),("NNN (iPhone) — App Store","https://apps.apple.com/ru/app/nnn/id6830288454"),("V2RC (с рекламой) — App Store","https://apps.apple.com/ru/app/id6748362312")]),
     "connect_android":("📱 Android","Установи v2RayTun из Google Play.",[("v2RayTun — Google Play","https://play.google.com/store/apps/details?id=com.v2raytun.android"),("Happ — официальный сайт","https://happ.info/")]),
     "connect_windows":("💻 Windows","Скачай v2RayTun для Windows с официального сайта.",[("Скачать v2RayTun","https://v2raytun.com/"),("Happ — Windows","https://github.com/Happ-proxy/happ-desktop/releases/latest")]),
     "connect_mac":("💻 macOS","Установи OneXray или скачай v2RayTun для macOS с официального сайта.",[("OneXray — App Store","https://apps.apple.com/ru/app/onexray/id6745748773"),("v2RayTun","https://v2raytun.com/")]),
     "connect_tv":("📺 Android TV","Установи v2RayTun на телевизор. Перенеси личную ссылку с телефона и добавь её в приложение.",[("v2RayTun — официальный сайт","https://v2raytun.com/")])}
    title,description,downloads=platforms[callback_data]
    buttons=[[{"text":label,"url":url}] for label,url in downloads]
    send("<b>"+title+"</b>\n\n"+description+link_text+"\n\n1. Открой приложение.\n2. Нажми «+» или добавление подписки.\n3. Вставь URL из буфера обмена, сохрани и обнови список серверов.\n4. Выбери сервер и включи VPN. Разреши создание VPN-конфигурации, если устройство попросит.\n\nЕсли не получилось — напиши в поддержку.",keyboard=False,inline=buttons+copy_buttons(order)+[[{"text":"Поддержка","callback_data":"support_info"}],[{"text":"Назад","callback_data":"connect_menu"}],*back_buttons()],html=True,banner="help")
  elif callback_data=="my_subscription":
   if chat.get("type")!="private": return {"ok":True}
   user=bot_user()
   if not user or not user.subscription_expires_at or user.subscription_expires_at<=datetime.utcnow():
    pending=Order.query.filter_by(user_id=user.id).filter(Order.yookassa_payment_id.isnot(None),Order.status.in_(("awaiting_payment","awaiting_review","processing","error"))).order_by(Order.id.desc()).first() if user else None
    if pending:
     send("Есть заказ, ожидающий подтверждения или выдачи подписки.",keyboard=False,inline=[[{"text":"Проверить оплату","callback_data":"check_payment:"+str(pending.id)}],*back_buttons()])
    else:
     send("Действующей подписки нет.",keyboard=False,inline=main_buttons())
   else:
    order=Order.query.filter_by(user_id=user.id,status="active").filter(Order.subscription_url.isnot(None)).order_by(Order.created_at.desc()).first()
    remaining=max(1,int(((user.subscription_expires_at-datetime.utcnow()).total_seconds()+59)//60))
    days,minutes=divmod(remaining,1440)
    hours,minutes=divmod(minutes,60)
    kind="Пробный период" if order and order.tariff_key=="trial" else "Платная подписка"
    send_access(order,f"🟢 Активная подписка\n{kind}\nОсталось: {days} дн. {hours} ч. {minutes} мин.\nДействует до {(user.subscription_expires_at+timedelta(hours=3)).strftime('%d.%m.%Y %H:%M')} (МСК)")
  elif callback_data in ("my_devices","devices_reset","devices_reset_confirm"):
   if chat.get("type")!="private": return {"ok":True}
   user=bot_user()
   if not user or not user.h1_client_name:
    send("У тебя пока нет подключённой подписки.",keyboard=False,inline=back_buttons())
    return {"ok":True}
   base=os.getenv("H1_API_BASE","").rstrip("/")
   api_token=os.getenv("H1_API_TOKEN","").strip()
   if not base or not api_token:
    send("Управление устройствами временно недоступно.",keyboard=False,inline=back_buttons())
    return {"ok":True}
   try:
    headers={"Authorization":"Bearer "+api_token}
    if callback_data=="devices_reset":
     send("Сбросить все привязки устройств? Подписка и её срок сохранятся. Устройства смогут зарегистрироваться повторно при обновлении подписки. Это не гарантирует остановку уже открытых VPN-соединений.",keyboard=False,inline=[[{"text":"Подтвердить сброс","callback_data":"devices_reset_confirm"}],[{"text":"Отмена","callback_data":"my_devices"}]])
     return {"ok":True}
    if callback_data=="devices_reset_confirm":
     response=requests.patch(base+"/clients/"+urllib.parse.quote(user.h1_client_name,safe="")+"/reset-devices",headers=headers,json={},timeout=(3,10),allow_redirects=False)
     if response.status_code!=200 or response.json().get("ok") is not True: raise RuntimeError("device reset failed")
    response=requests.get(base+"/info",headers=headers,params={"name":user.h1_client_name},timeout=(3,10),allow_redirects=False)
    if response.status_code!=200: raise RuntimeError("device lookup failed")
    payload=response.json()
    client=payload.get("client",payload)
    devices=client.get("devices")
    if not isinstance(devices,list): raise RuntimeError("device list unavailable")
    limit=int(client.get("device_limit") or 0)
    lines=["📱 Мои устройства",f"Зарегистрировано: {len(devices)} / {limit if limit else 'без лимита'}"]
    if callback_data=="devices_reset_confirm": lines.append("Сброс привязок выполнен.")
    for i,device in enumerate(devices[:20],1):
     if not isinstance(device,dict): continue
     agent=str(device.get("user_agent") or "")
     platform=next((label for marker,label in (("iphone","iPhone"),("ipad","iPad"),("android","Android"),("windows","Windows"),("mac","Mac"),("linux","Linux")) if marker in agent.lower()),"Устройство")
     seen=device.get("last_seen")
     try: last=datetime.utcfromtimestamp(float(seen)).strftime("%d.%m.%Y %H:%M UTC")
     except (ValueError,TypeError,OverflowError,OSError): last="неизвестно"
     lines.append(f"{i}. {platform}\nПоследнее обновление: {last}")
    if not devices: lines.append("Нет зарегистрированных устройств.")
    buttons=[[{"text":"Обновить список","callback_data":"my_devices"}]]
    if devices: buttons.append([{"text":"Сбросить все привязки","callback_data":"devices_reset"}])
    buttons.extend(back_buttons())
    send("\n\n".join(lines),keyboard=False,inline=buttons)
   except Exception as exc:
    app.logger.warning("Telegram device management failed: %s",type(exc).__name__)
    send("Не удалось получить или изменить устройства. Попробуй позже или обратись в поддержку.",keyboard=False,inline=[[{"text":"Повторить","callback_data":"my_devices"}],*back_buttons()])
  elif callback_data=="main_menu":
   welcome_menu()
  elif callback_data=="about_vpn":
   send("🎁 Попробуй FlankVPN на 1 день бесплатно!\n\n∞ Безлимитный трафик.\n📱 До 3 устройств.\n🚀 Подключение через 4net Proxy / OneXray (iPhone) или v2RayTun (Android / Windows).\n\nРегистрация по email не нужна. Без банковской карты.",keyboard=False,inline=[[{"text":"🔑 1 день бесплатно","callback_data":"claim_trial"}],[{"text":"💳 Купить подписку","callback_data":"show_tariffs"},{"text":"← Главное меню","callback_data":"main_menu"}]])
  elif callback_data=="show_tariffs":
   show_tariffs()
  elif callback_data=="support_info":
   support_screen()
  elif callback_data=="account_auth":
   send("Доступ привязан к Telegram. Регистрация не нужна.",keyboard=False)
  elif callback_data.startswith("tariff:"):
   key=callback_data.split(":",1)[1]
   if key not in ("1","3","12"):
    send("Неизвестный тариф. Открой раздел «Тарифы» ещё раз.")
   else:
    draft=TelegramCheckoutDraft.query.filter_by(telegram_id=telegram_id).first()
    if not draft:
     draft=TelegramCheckoutDraft(telegram_id=telegram_id)
     db.session.add(draft)
    draft.pending_tariff=key; draft.promo_code=None; draft.awaiting_promo=False; draft.nickname=None; draft.awaiting_nickname=False; draft.updated_at=datetime.utcnow()
    db.session.commit()
    show_payment_methods(key)

  elif callback_data.startswith("promo:"):
   key=callback_data.split(":",1)[1]
   if key not in ("1","3","12"): return {"ok":True}
   draft=TelegramCheckoutDraft.query.filter_by(telegram_id=telegram_id).first()
   if not draft:
    draft=TelegramCheckoutDraft(telegram_id=telegram_id); db.session.add(draft)
   draft.pending_tariff=key; draft.awaiting_promo=True; draft.promo_code=None
   db.session.commit()
   send("🎁 Введи промокод одним сообщением.",keyboard=False,inline=[[{"text":"Отмена","callback_data":"tariff:"+key}]])
  elif callback_data.startswith("buy:"):
   parts=callback_data.split(":")
   if len(parts)!=3 or parts[1] not in ("trial","1","3","12") or parts[2]!="sbp":
    send("Не удалось определить тариф или способ оплаты. Выбери тариф ещё раз.")
   else:
    key=parts[1]; tariff=TARIFFS[key]
    draft=TelegramCheckoutDraft.query.filter_by(telegram_id=telegram_id).first()
    if key not in ("trial","1","3","12"):
     send("Сначала выбери тариф ещё раз.")
    else:
     shop_id=os.getenv("YOOKASSA_SHOP_ID","").strip()
     secret_key=os.getenv("YOOKASSA_SECRET_KEY","").strip()
     if not shop_id or not secret_key:
      send("Онлайн-оплата временно не настроена. Напиши в поддержку или попробуй позже.")
     else:
      try:
       shadow=bot_user(True)
       if key=="trial":
        linked=TelegramAccount.query.filter_by(telegram_id=telegram_id).first()
        if linked:
         shadow=db.session.get(User,linked.user_id) or shadow
        existing=Order.query.filter(or_(Order.user_id==shadow.id,Order.telegram_id==telegram_id),Order.tariff_key=="trial").order_by(Order.id.desc()).first()
        if existing:
         if existing.status=="active" and existing.subscription_url and shadow.subscription_expires_at and shadow.subscription_expires_at>datetime.utcnow():
          send_access(existing,"Пробная подписка активна")
         else:
          buttons=[]
          if existing.status=="awaiting_payment" and existing.yookassa_payment_id:
           try:
            resp=requests.get("https://api.yookassa.ru/v3/payments/"+urllib.parse.quote(existing.yookassa_payment_id,safe=""),auth=(shop_id,secret_key),timeout=(3,8))
            resp.raise_for_status()
            url=(resp.json().get("confirmation") or {}).get("confirmation_url")
            if url: buttons.append([{"text":"Продолжить оплату","url":url}])
           except requests.RequestException:
            pass
          buttons.append([{"text":"Проверить оплату","callback_data":"check_payment:"+str(existing.id)}])
          send("Пробный период уже оформлен. Проверь оплату существующего заказа.",keyboard=False,inline=buttons+back_buttons())
         return {"ok":True}
        if shadow.subscription_expires_at or Order.query.filter_by(user_id=shadow.id,status="active").first() or not reserve_trial(shadow,telegram_id):
         db.session.rollback()
         send("Пробный период доступен только один раз новым пользователям.",keyboard=False,inline=back_buttons())
         return {"ok":True}
       promo=bot_promo(draft.promo_code,shadow) if key!="trial" and draft and draft.pending_tariff==key and draft.promo_code else None
       if draft and draft.pending_tariff==key and draft.promo_code and not promo:
        send("Промокод больше недоступен. Выбери тариф заново."); return {"ok":True}
       discount=promo.discount_percent if promo else 0
       amount=int(round(tariff["price"]*(100-discount)/100))
       order=Order(promo_code=promo.code if promo else None,discount_percent=discount,user_id=shadow.id,nickname=shadow.nickname,email="",telegram_id=telegram_id,tariff_key=key,amount=amount,payment_method="sbp",status="awaiting_payment")
       db.session.add(order)
       db.session.flush()
       response=requests.post("https://api.yookassa.ru/v3/payments",
        auth=(shop_id,secret_key),
        headers={"Idempotence-Key":f"flankvpn-telegram-order-{order.id}","Content-Type":"application/json"},
        json={"amount":{"value":f"{order.amount}.00","currency":"RUB"},"payment_method_data":{"type":"sbp"},"capture":True,
         "confirmation":{"type":"redirect","return_url":"https://t.me/flankvpn_bot?start=payment_"+str(order.id)},
         "description":f"FlankVPN Telegram order #{order.id}",
         "metadata":{"order_id":str(order.id),"user_id":str(order.user_id),"tariff_key":order.tariff_key,"telegram_id":telegram_id}},
        timeout=20)
       response.raise_for_status()
       payment_data=response.json()
       payment_id=payment_data.get("id")
       confirmation_url=(payment_data.get("confirmation") or {}).get("confirmation_url")
       if not payment_id or not confirmation_url: raise RuntimeError("ЮKassa не вернула ID платежа или ссылку оплаты.")
       order.yookassa_payment_id=payment_id
       db.session.commit()
       send(f"🧾 Заказ FlankVPN #{order.id}\n\nТариф: {tariff['title']}\n"+f"К оплате: {order.amount} ₽\nСпособ оплаты: СБП\n\nЗаверши оплату на защищённой странице ЮKassa. Не отправляй данные карты в чат. После подтверждения платежа подписка автоматически придёт сюда отдельным сообщением.",
        keyboard=False,inline=[[{"text":"💳 Перейти к оплате","url":confirmation_url}],[{"text":"Проверить оплату","callback_data":"check_payment:"+str(order.id)}]])
      except Exception as exc:
       db.session.rollback()
       app.logger.exception("Could not create YooKassa payment for Telegram order")
       detail=""
       if isinstance(exc,requests.HTTPError) and exc.response is not None:
        try:
         error_data=exc.response.json()
         reason=str(error_data.get("description") or error_data.get("type") or error_data.get("code") or "ошибка API")
        except Exception:
         reason="ошибка API"
        detail=f" ЮKassa ответила HTTP {exc.response.status_code}: {reason[:220]}"
       elif isinstance(exc,requests.RequestException):
        detail=" Не удалось связаться с ЮKassa. Проверь соединение сервера и доступность API."
       elif isinstance(exc,RuntimeError):
        detail=" ЮKassa не вернула корректную ссылку оплаты."
       send("Не удалось создать платёж."+detail+" Попробуй позже. Если деньги уже списались, не создавай повторный платёж — напиши в поддержку.")
  elif callback_data.startswith("paid:"):
   try: order_id=int(callback_data.split(":",1)[1])
   except (ValueError,IndexError): order_id=0
   order=db.session.get(Order,order_id) if order_id else None
   if not order or order.telegram_id!=telegram_id:
    send("Не удалось найти твой заказ. Открой «Мои заказы» или напиши в поддержку.")
   elif order.status=="awaiting_payment":
    order.status="awaiting_review"
    try:
     db.session.commit()
     tariff_title=TARIFFS.get(order.tariff_key,{}).get("title",order.tariff_key)
     method_title=PAYMENTS.get(order.payment_method,{}).get("title",order.payment_method)
     stars_notice_after_payment(o)
  # Telegram-уведомление о заказе отключено.
     send(f"Заявка на проверку оплаты заказа #{order.id} отправлена. Доступ будет подготовлен после подтверждения администратором.")
    except Exception:
     db.session.rollback()
     app.logger.exception("Could not mark Telegram order as awaiting review")
     send("Не получилось отправить заявку. Попробуй ещё раз.")
   elif order.status=="awaiting_review":
    send(f"Заказ #{order.id} уже ожидает проверки оплаты.")
   else:
    send(f"Текущий статус заказа #{order.id}: {order.status}. Если нужна помощь, напиши в поддержку.")
  return {"ok":True}
 draft=TelegramCheckoutDraft.query.filter_by(telegram_id=telegram_id).first()
 if draft and draft.awaiting_promo and text_in and not text_in.startswith("/") and draft.pending_tariff in ("1","3","12"):
  promo=bot_promo(text_in.strip().upper(),bot_user(True))
  if not promo:
   send("Промокод недействителен или уже использован. Попробуй другой.",keyboard=False,inline=[[{"text":"Отмена","callback_data":"tariff:"+draft.pending_tariff}]])
   return {"ok":True}
  draft.promo_code=promo.code; draft.awaiting_promo=False; db.session.commit()
  show_payment_methods(draft.pending_tariff,promo)
  return {"ok":True}
 if cmd=="/start" or text_in=="🏠 Главное меню":
  try:
   requests.post("https://api.telegram.org/bot"+token+"/setChatMenuButton",json={"chat_id":chat_id,"menu_button":{"type":"commands"}},timeout=8).raise_for_status()
  except Exception:
   app.logger.warning("Could not restore Telegram command menu")
  welcome_menu()
 elif text_in in ("🌐 Тарифы","/tariffs"):
  show_tariffs()
 elif text_in in ("📦 Мои заказы","/orders"):
  order_filter=(Order.telegram_id==telegram_id)
  orders=Order.query.filter(order_filter).order_by(Order.created_at.desc()).limit(10).all()
  if not orders: send("Заказов пока нет. Выбери «🌐 Тарифы», чтобы оформить подписку.")
  else:
   labels={"awaiting_payment":"ожидает оплаты","awaiting_review":"проверяется оплата","processing":"создаётся доступ","active":"активна","rejected":"отклонён","error":"ошибка выдачи"}
   lines=["Твои последние заказы:"]
   for order in orders:
    title=TARIFFS.get(order.tariff_key,{}).get("title","Заказ")
    lines.append(f"#{order.id} · {title} · {order.amount} ₽ · {labels.get(order.status,order.status)}")
   send("\n".join(lines))
 elif text_in in ("🔐 Моя подписка","/subscription"):
  order_filter=(Order.telegram_id==telegram_id)
  active_order=Order.query.filter(order_filter,Order.status=="active",Order.subscription_url.isnot(None)).order_by(Order.created_at.desc()).first()
  if not active_order:
   send("Активная подписка не найдена. Если ты только что оплатил, подожди подтверждения платежа или напиши в поддержку.")
  else:
   title=TARIFFS.get(active_order.tariff_key,{}).get("title",active_order.tariff_key)
   send(f"🔐 Твоя подписка FlankVPN\nСтатус: активна\nТариф: {title}\nЗаказ: #{active_order.id}\n\nСсылка для подключения:\n{active_order.subscription_url}\n\nСрок действия управляется VPN-сервером. Здесь отображается последний успешно активированный заказ.",keyboard=False)
 elif text_in in ("💬 Поддержка","/support"):
  support_screen()
 elif text_in in ("👤 Аккаунт","/account"):
  linked=TelegramAccount.query.filter_by(telegram_id=telegram_id).first()
  user=db.session.get(User,linked.user_id) if linked else None
  if user and not user.email.endswith("@telegram.flankvpn.local"):
   send("👤 Твой аккаунт FlankVPN\nEmail: "+user.email+"\n\nДля входа с другого Telegram используй /login. Для нового аккаунта — /register.",keyboard=False)
  else:
   send("👤 Аккаунт ещё не зарегистрирован.\n\n/register — создать аккаунт по email и паролю\n/login — войти в существующий аккаунт",keyboard=False)
 elif cmd=="/support" and len(arg)>=3:
  account=TelegramAccount.query.filter_by(telegram_id=telegram_id).first()
  user=db.session.get(User,account.user_id) if account else None
  username=(from_user.get("username") or "").strip()
  nickname=user.nickname if user else ("@"+username if username else str(from_user.get("first_name") or "Telegram-клиент"))
  email=user.email if user else ""
  item=SupportMessage(user_id=user.id if user else None,nickname=nickname,email=email,message="[Telegram] "+arg[:1900])
  db.session.add(item)
  try:
   db.session.commit()
   notify_admin_telegram(f"✉️ Обращение из Telegram #{item.id}\nОт: {nickname}\nEmail: {email or 'не привязан'}\nСообщение: {arg[:1000]}")
   send("Сообщение отправлено в поддержку FlankVPN. Мы получили обращение.")
  except Exception:
   db.session.rollback()
   app.logger.exception("Could not save Telegram support message")
   send("Не получилось сохранить обращение. Попробуй ещё раз позже.")
 else:
  send("Выбери пункт меню или используй /start.")
 return {"ok":True}

@app.route("/checkout",methods=["POST"])
@login_required
def checkout():
 k=(request.form.get("tariff") or "").strip()
 if k not in TARIFFS or k=="game":
  flash("Выбери тариф.","error")
  return redirect(url_for("dashboard"))
 if k=="trial":
  order=activate_free_trial(current_user)
  if order and order.status=="active":
   session["show_connect_guide"]=True
   if order.email: send_subscription_email(order)
   flash("Пробный доступ на 24 часа активирован!","success")
  elif order: flash("Не удалось выдать доступ. Обратись в поддержку.","error")
  else: flash("Пробный период доступен один раз новым пользователям.","error")
  return redirect(url_for("dashboard"))
 shop_id=os.getenv("YOOKASSA_SHOP_ID","").strip()
 secret_key=os.getenv("YOOKASSA_SECRET_KEY","").strip()
 if not shop_id or not secret_key:
  flash("Оплата через СБП временно не настроена. Попробуй позже.","error")
  return redirect(url_for("dashboard"))
 t=TARIFFS[k]
 if k=="trial":
  existing=Order.query.filter_by(user_id=current_user.id,tariff_key="trial").order_by(Order.id.desc()).first()
  if existing and existing.status=="awaiting_payment" and existing.amount in (10,39,50):
   return redirect(url_for("payment",oid=existing.id))
  if existing or current_user.subscription_expires_at or Order.query.filter_by(user_id=current_user.id,status="active").first():
   flash("Пробный период доступен только один раз новым пользователям.","error")
   return redirect(url_for("dashboard"))
 entered_code=(request.form.get("promo_code") or "").strip().upper() if k!="trial" else ""
 promo=None; discount=0; amount=t["price"]
 if entered_code:
  promo=PromoCode.query.filter_by(code=entered_code,active=True).first()
  if not promo or (promo.expires_at and promo.expires_at<datetime.utcnow()) or (promo.usage_limit is not None and PromoCodeRedemption.query.filter_by(promo_code_id=promo.id).count()>=promo.usage_limit):
   flash("Промокод недействителен или срок его действия истёк.","error"); return redirect(url_for("dashboard")+"#buy")
  if PromoCodeRedemption.query.filter_by(promo_code_id=promo.id,user_id=current_user.id).first():
   flash("Ты уже использовал этот промокод.","error"); return redirect(url_for("dashboard")+"#buy")
  discount=int(promo.discount_percent)
  if discount<1 or discount>90: flash("Некорректная скидка по промокоду.","error"); return redirect(url_for("dashboard")+"#buy")
  amount=int(round(t["price"]*(100-discount)/100))
 try:
  requested_devices=int(request.form.get("requested_devices","3"))
  traffic_limit_gb=int(request.form.get("traffic_limit_gb","0"))
 except (TypeError,ValueError):
  flash("Проверь выбранные устройства и лимит трафика.","error"); return redirect(url_for("tariffs"))
 if requested_devices not in (1,2,3) or traffic_limit_gb<0 or traffic_limit_gb>1000 or (traffic_limit_gb and traffic_limit_gb%50):
  flash("Допустимо от 1 до 3 устройств и трафик от 0 до 1000 ГБ с шагом 50 ГБ.","error"); return redirect(url_for("tariffs"))
 if k=="trial" and not reserve_trial(current_user):
  db.session.rollback()
  flash("Пробный период уже оформлен.","error")
  return redirect(url_for("dashboard"))
 o=Order(user_id=current_user.id,nickname=current_user.nickname,email=current_user.email,tariff_key=k,amount=amount,payment_method="sbp",status="awaiting_payment",promo_code=promo.code if promo else None,discount_percent=discount,requested_devices=requested_devices,traffic_limit_gb=traffic_limit_gb)
 db.session.add(o)
 db.session.commit()
 funnel_mark("checkout",order_id=o.id,user_id=current_user.id)
 return redirect(url_for("payment",oid=o.id))

@app.route("/promo/preview",methods=["POST"])
@login_required
def promo_preview():
 data=request.get_json(silent=True) or {}
 code=str(data.get("code") or "").strip().upper()
 tariff=str(data.get("tariff") or "1").strip()
 if tariff not in TARIFFS or tariff in ("trial","game"):
  return {"ok":False,"message":"Сначала выбери тариф."},400
 if not code:
  return {"ok":False,"message":"Введи промокод."},400
 promo=PromoCode.query.filter_by(code=code,active=True).first()
 if not promo or (promo.expires_at and promo.expires_at<datetime.utcnow()):
  return {"ok":False,"message":"Промокод не найден или срок его действия истёк."},400
 if promo.usage_limit is not None and PromoCodeRedemption.query.filter_by(promo_code_id=promo.id).count()>=promo.usage_limit:
  return {"ok":False,"message":"Лимит использований промокода исчерпан."},400
 if PromoCodeRedemption.query.filter_by(promo_code_id=promo.id,user_id=current_user.id).first():
  return {"ok":False,"message":"Ты уже использовал этот промокод."},400
 discount=int(promo.discount_percent)
 if discount<1 or discount>90:
  return {"ok":False,"message":"Для промокода настроена некорректная скидка."},400
 base=int(TARIFFS[tariff]["price"])
 amount=int(round(base*(100-discount)/100))
 return {"ok":True,"code":promo.code,"discount":discount,"base":base,"amount":amount,"saving":base-amount}

@app.route("/payment/<int:oid>")
@login_required
def payment(oid):
 o=db.session.get(Order,oid)
 if not o or o.user_id!=current_user.id: abort(404)
 if o.status=="active" and o.subscription_url: return redirect(url_for("payment_return",oid=oid))
 if o.status!="awaiting_payment":
  flash("Платёж требует проверки. Если деньги уже списались, не создавай новый заказ.","error" if o.status=="error" else "info")
  return redirect(url_for("dashboard"))
 shop_id=os.getenv("YOOKASSA_SHOP_ID","").strip(); secret_key=os.getenv("YOOKASSA_SECRET_KEY","").strip()
 if not shop_id or not secret_key: flash("Оплата через СБП временно не настроена.","error"); return redirect(url_for("dashboard"))
 try:
  if o.yookassa_payment_id:
   response=requests.get("https://api.yookassa.ru/v3/payments/"+urllib.parse.quote(o.yookassa_payment_id,safe=""),auth=(shop_id,secret_key),timeout=15); response.raise_for_status(); data=response.json()
   if data.get("status")=="succeeded" and data.get("paid") is True: return redirect(url_for("payment_return",oid=oid))
   confirmation_url=(data.get("confirmation") or {}).get("confirmation_url")
   if not confirmation_url: raise RuntimeError("ЮKassa не вернула ссылку оплаты.")
  else:
   response=requests.post("https://api.yookassa.ru/v3/payments",auth=(shop_id,secret_key),headers={"Idempotence-Key":f"flankvpn-order-{o.id}","Content-Type":"application/json"},json={"amount":{"value":f"{o.amount}.00","currency":"RUB"},"payment_method_data":{"type":"sbp"},"capture":True,"confirmation":{"type":"redirect","return_url":url_for("payment_return",oid=oid,_external=True)},"description":f"FlankVPN order #{o.id}","metadata":{"order_id":str(o.id),"user_id":str(o.user_id),"tariff_key":o.tariff_key}},timeout=20); response.raise_for_status(); data=response.json()
   payment_id=data.get("id"); confirmation_url=(data.get("confirmation") or {}).get("confirmation_url")
   if not payment_id or not confirmation_url: raise RuntimeError("ЮKassa не вернула ID платежа или ссылку оплаты.")
   o.yookassa_payment_id=payment_id; db.session.commit()
  return render_template("payment.html",order=o,tariff=TARIFFS[o.tariff_key],payment={"title":"СБП"},confirmation_url=confirmation_url)
 except Exception:
  db.session.rollback(); app.logger.exception("Could not create or resume YooKassa payment for order %s",o.id)
  flash("Не удалось подготовить оплату. Если деньги уже списались, не создавай новый заказ.","error"); return redirect(url_for("dashboard"))
@app.route("/payment/return/<int:oid>")
@login_required
def payment_return(oid):
 o=db.session.get(Order,oid)
 if not o or o.user_id!=current_user.id: abort(404)
 if o.yookassa_payment_id and o.status!="active":
  shop_id=os.getenv("YOOKASSA_SHOP_ID","").strip()
  secret_key=os.getenv("YOOKASSA_SECRET_KEY","").strip()
  if shop_id and secret_key:
   try:
    response=requests.get("https://api.yookassa.ru/v3/payments/"+urllib.parse.quote(o.yookassa_payment_id,safe=""),auth=(shop_id,secret_key),timeout=12)
    response.raise_for_status()
    paid_data=response.json()
    amount=paid_data.get("amount") or {}
    metadata=paid_data.get("metadata") or {}
    valid=(paid_data.get("status")=="succeeded" and paid_data.get("paid") is True and amount.get("currency")=="RUB" and round(float(amount.get("value",0)),2)==float(o.amount) and str(metadata.get("order_id",""))==str(o.id))
    if valid and o.status in ("awaiting_payment","awaiting_review","error"):
     claimed=Order.query.filter(Order.id==oid,Order.status.in_(("awaiting_payment","awaiting_review","error"))).update({Order.status:"processing"},synchronize_session=False)
     db.session.commit()
     if claimed!=1: return redirect(url_for("dashboard"))
     o=db.session.get(Order,oid)
     try:
      provision(o)
      record_promo_redemption(o)
      award_referral_reward(o)
      if o.email: send_subscription_email(o)
     except Exception:
      db.session.rollback(); o=db.session.get(Order,oid)
      if o: o.status="error"; o.error_message="Оплата подтверждена, но выдача подписки не удалась."; db.session.commit()
      app.logger.exception("Return-page provisioning failed for order %s",oid)
   except Exception: app.logger.exception("Could not verify payment on return for order %s",oid)
 # Once payment and provisioning are complete, send the customer to the
 # dedicated subscription page (QR code + copyable personal URL), never home.
 o=db.session.get(Order,oid)
 if o and o.status=="active" and o.subscription_url:
  session["show_connect_guide"]=True
  return redirect(url_for("dashboard"))
 return render_template("payment_return.html",order=o)
@app.route("/subscription/<int:oid>")
@login_required
def subscription_page(oid):
 o=db.session.get(Order,oid)
 if not o or o.user_id!=current_user.id: abort(404)
 if o.status!="active" or not o.subscription_url:
  return redirect(url_for("payment_return",oid=oid))
 return render_template("payment_return.html",order=o)
@app.route("/payment/<int:oid>/paid",methods=["POST"])
@login_required
def paid(oid):
 o=db.session.get(Order,oid)
 if not o or o.user_id!=current_user.id: abort(404)
 if o.status=="awaiting_payment":
  o.status="awaiting_review"; db.session.commit()
  # Telegram-уведомление о заказе отключено.
  flash("Заявка отправлена. Администратор проверит поступление денег.","success")
 return redirect(url_for("dashboard"))
@app.route("/yookassa/webhook",methods=["POST"])
@csrf.exempt
def yookassa_webhook():
 payload=request.get_json(silent=True) or {}
 if payload.get("event")!="payment.succeeded": return {"ok":True,"ignored":True},200
 obj=payload.get("object") or {}
 payment_id=str(obj.get("id") or "").strip()
 if not payment_id: return {"error":"missing payment id"},400
 return process_yookassa_payment(payment_id)

def process_yookassa_payment(payment_id, pending_only=False):
 shop_id=os.getenv("YOOKASSA_SHOP_ID","").strip()
 secret_key=os.getenv("YOOKASSA_SECRET_KEY","").strip()
 if not shop_id or not secret_key: return {"error":"payment verification unavailable"},503
 try:
  response=requests.get("https://api.yookassa.ru/v3/payments/"+urllib.parse.quote(payment_id,safe=""),auth=(shop_id,secret_key),timeout=15)
  response.raise_for_status()
  paid=response.json()
 except Exception:
  app.logger.exception("Could not verify YooKassa payment %s",payment_id)
  return {"error":"could not verify payment"},503
 if paid.get("status")!="succeeded" or paid.get("paid") is not True: return {"ok":True,"ignored":True},200
 meta=paid.get("metadata") or {}
 try: order_id=int(meta.get("order_id",""))
 except (TypeError,ValueError): return {"error":"missing order metadata"},400
 o=db.session.get(Order,order_id)
 if not o: return {"error":"order not found"},404
 if o.yookassa_payment_id!=payment_id: return {"error":"payment/order mismatch"},409
 amount=paid.get("amount") or {}
 try: amount_value=round(float(amount.get("value")),2)
 except (TypeError,ValueError): return {"error":"invalid amount"},400
 if amount.get("currency")!="RUB" or amount_value!=float(o.amount): return {"error":"amount mismatch"},409
 if o.status=="active": return {"ok":True,"already_processed":True},200
 # Atomically claim the order so duplicate YooKassa notifications cannot
 # provision the same order concurrently and add the paid days twice.
 claimable=("awaiting_payment","awaiting_review") if pending_only else ("awaiting_payment","awaiting_review","error")
 claimed=Order.query.filter(
  Order.id==order_id,
  Order.yookassa_payment_id==payment_id,
  Order.status.in_(claimable)
 ).update({Order.status:"processing"},synchronize_session=False)
 db.session.commit()
 if claimed!=1:
  latest=db.session.get(Order,order_id)
  if latest and latest.status in ("processing","active"):
   return {"ok":True,"already_processing":True},200
  return {"ok":True,"ignored":True},200
 try:
  o=db.session.get(Order,order_id)
  provision(o)
  record_promo_redemption(o)
  award_referral_reward(o)
  if o.email: send_subscription_email(o)
  if o.telegram_id and o.subscription_url and os.getenv("TELEGRAM_BOT_TOKEN","").strip():
   bot_token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
   try:
    import json
    title="Пробный период" if o.tariff_key=="trial" else TARIFFS.get(o.tariff_key,{}).get("title",o.tariff_key)
    tg_text=f"💚 <b>Подписка FlankVPN активирована!</b>\n\nТариф: {escape(title)}\n\n🔑 Твоя ссылка (нажми, чтобы скопировать):\n<code>{escape(o.subscription_url)}</code>\n\nНажми «Подключиться» и выбери своё устройство."
    access_buttons=[[{"text":"🔗 Подключиться","callback_data":"connect_menu","style":"primary"}],[{"text":"📖 Инструкция","callback_data":"connect_menu"}],[{"text":"QR-код","callback_data":"subscription_qr"},{"text":"Моя подписка","callback_data":"my_subscription"}]]
    if 1<=len(o.subscription_url)<=256: access_buttons.insert(1,[{"text":"Скопировать ссылку","copy_text":{"text":o.subscription_url}}])
    qr_image=qrcode.make(o.subscription_url)
    qr_buffer=io.BytesIO()
    qr_image.save(qr_buffer,format="PNG")
    qr_buffer.seek(0)
    photo_response=requests.post("https://api.telegram.org/bot"+bot_token+"/sendPhoto",
     data={"chat_id":o.telegram_id,"caption":tg_text,"parse_mode":"HTML","reply_markup":json.dumps({"inline_keyboard":access_buttons},ensure_ascii=False)},
     files={"photo":("flankvpn-subscription.png",qr_buffer.getvalue(),"image/png")},timeout=20)
    photo_response.raise_for_status()
    if not photo_response.json().get("ok"):
     raise RuntimeError("Telegram sendPhoto returned ok=false")
   except Exception:
    app.logger.exception("Could not send subscription QR to Telegram for order %s",o.id)
    try:
     fallback=requests.post("https://api.telegram.org/bot"+bot_token+"/sendMessage",
      json={"chat_id":o.telegram_id,"text":f"💚 Спасибо за оплату FlankVPN! Оплата подтверждена.\nСсылка для подключения:\n{o.subscription_url}\n\nQR-код отправить не удалось; используй ссылку выше.","disable_web_page_preview":True},timeout=10)
     fallback.raise_for_status()
    except Exception:
     app.logger.exception("Could not send subscription link fallback to Telegram for order %s",o.id)
  stars_notice_after_payment(o)
  return {"ok":True},200
 except Exception:
  db.session.rollback()
  o=db.session.get(Order,order_id)
  if o and o.status!="active": o.status="error"; o.error_message="Оплата подтверждена, но выдача подписки не удалась; проверь админку." ; db.session.commit()
  app.logger.exception("Paid order %s could not be provisioned",order_id)
  return {"error":"subscription provisioning failed"},500
@app.route("/payment-sbp-qr.png")
def payment_sbp_qr():
 payment_url="https://www.tbank-online.com/rm/r_vAnkhgISyw.ZkhuMWpXtK/UbHFv58761"
 image=qrcode.make(payment_url)
 output=io.BytesIO()
 image.save(output,format="PNG")
 output.seek(0)
 return send_file(output,mimetype="image/png",max_age=3600)

@app.route("/subscription-qr/<int:oid>.png")
@login_required
def qr(oid):
 o=db.session.get(Order,oid)
 if not o or o.user_id!=current_user.id or not o.subscription_url: abort(404)
 im=qrcode.make(o.subscription_url); out=io.BytesIO(); im.save(out,format="PNG"); out.seek(0); return send_file(out,mimetype="image/png")


@app.before_request
def disable_clicker_routes():
 if request.path == "/game" or request.path.startswith("/game/"):
  abort(404)

@app.route("/game")
@login_required
def game():
 state=game_state_for(current_user)
 purchases=GamePurchase.query.filter_by(user_id=current_user.id).order_by(GamePurchase.created_at.desc()).limit(10).all()
 upgrades={k:{**v,"price":v["base"]*(2**(state.click_power-1) if k=="power" else 2**state.income_per_second)} for k,v in GAME_UPGRADES.items()}
 income_rate=state.income_per_second + (state.click_power if state.autoclicker else 0)
 campaign=get_game_campaign()
 leaderboard=User.query.join(GameState,GameState.user_id==User.id).order_by(GameState.contest_points.desc(),User.nickname.asc()).limit(100).all()
 return render_template("game.html",state=state,upgrades=upgrades,purchases=purchases,payments=PAYMENTS,income_rate=income_rate,campaign=campaign,leaderboard=leaderboard,now=datetime.utcnow(),coins_per_vpn_day=COINS_PER_VPN_DAY,next_vpn_day_price=COINS_PER_VPN_DAY+2000*state.redeem_count,redeem_count=state.redeem_count)

@app.route("/game/tap",methods=["POST"])
@login_required
def game_tap():
 state=game_state_for(current_user)
 gained=state.click_power
 state.coins += gained
 campaign=get_game_campaign()
 now=datetime.utcnow()
 if campaign.start_at <= now < campaign.end_at:
  state.contest_points += gained
 db.session.commit()
 return {"coins":state.coins,"click_power":state.click_power,"income":state.income_per_second + (state.click_power if state.autoclicker else 0),"contest_points":state.contest_points}

@app.route("/game/upgrade/<kind>",methods=["POST"])
@login_required
def game_upgrade(kind):
 if kind not in GAME_UPGRADES: abort(404)
 wants_json=request.headers.get("X-Requested-With")=="fetch" or "application/json" in request.headers.get("Accept","")
 state=game_state_for(current_user)
 price=GAME_UPGRADES[kind]["base"]*(2**(state.click_power-1) if kind=="power" else 2**state.income_per_second)
 if state.coins<price:
  message="Не хватает игровых монет для улучшения."
  if wants_json:
   return {"ok":False,"message":message,"coins":state.coins,"click_power":state.click_power,"income":state.income_per_second + (state.click_power if state.autoclicker else 0),"contest_points":state.contest_points,"upgrades":{k:GAME_UPGRADES[k]["base"]*(2**(state.click_power-1) if k=="power" else 2**state.income_per_second) for k in GAME_UPGRADES}},400
  flash(message,"error")
 else:
  state.coins-=price
  if kind=="power": state.click_power+=1
  else: state.income_per_second+=1
  db.session.commit()
  message="Улучшение куплено!"
  if wants_json:
   return {"ok":True,"message":message,"kind":kind,"coins":state.coins,"click_power":state.click_power,"income":state.income_per_second + (state.click_power if state.autoclicker else 0),"contest_points":state.contest_points,"upgrades":{k:GAME_UPGRADES[k]["base"]*(2**(state.click_power-1) if k=="power" else 2**state.income_per_second) for k in GAME_UPGRADES}}
  flash(message,"success")
 return redirect(url_for("game"))

@app.route("/game/buy/autoclicker",methods=["POST"])
@login_required
def game_buy_autoclicker():
 state=game_state_for(current_user)
 if state.autoclicker:
  flash("Автокликер уже активирован.","success"); return redirect(url_for("game"))
 method=request.form.get("method","")
 if method not in PAYMENTS: abort(400)
 existing=GamePurchase.query.filter_by(user_id=current_user.id,item_key="autoclicker",status="awaiting_payment").first()
 if existing:
  flash("У тебя уже есть незавершённая заявка. Продолжи оплату ниже.","error"); return redirect(url_for("game_payment",pid=existing.id))
 purchase=GamePurchase(user_id=current_user.id,nickname=current_user.nickname,email=current_user.email,item_key="autoclicker",amount=100,payment_method=method)
 db.session.add(purchase); db.session.commit()
 # Telegram-уведомление о заказе отключено.
 return redirect(url_for("game_payment",pid=purchase.id))

@app.route("/game/payment/<int:pid>")
@login_required
def game_payment(pid):
 purchase=db.session.get(GamePurchase,pid)
 if not purchase or purchase.user_id!=current_user.id: abort(404)
 return render_template("game_payment.html",purchase=purchase,payment=PAYMENTS[purchase.payment_method])

@app.route("/game/payment/<int:pid>/paid",methods=["POST"])
@login_required
def game_paid(pid):
 purchase=db.session.get(GamePurchase,pid)
 if not purchase or purchase.user_id!=current_user.id: abort(404)
 if purchase.status=="awaiting_payment":
  try:
   purchase.status="awaiting_review"
   db.session.commit()
  except Exception:
   db.session.rollback()
   app.logger.exception("Could not mark autoclicker purchase %s as awaiting review",pid)
   flash("Не удалось отправить заявку. Попробуй ещё раз; если ошибка повторится, сообщи администратору.", "error")
   return redirect(url_for("game_payment",pid=pid))
  message=(f"💳 Клиент сообщил об оплате автокликера\nЗаявка #{purchase.id}\n"
           f"Никнейм: {purchase.nickname}\nEmail: {purchase.email}\n"
           f"Сумма: {purchase.amount} ₽\nСпособ: {PAYMENTS[purchase.payment_method]['title']}\n"
           "Проверь поступление денег в панели FlankVPN → Заказы и оплаты → Заявки на автокликер.")
  # Telegram-уведомление о заказе отключено.
  app.logger.info("Autoclicker purchase %s submitted for review by user %s",purchase.id,current_user.id)
  flash("Заявка отправлена на проверку. Она должна появиться в админке в разделе «Заявки на автокликер».", "success")
 elif purchase.status=="awaiting_review":
  flash("Эта заявка уже отправлена и ожидает проверки.", "success")
 elif purchase.status=="active":
  flash("Автокликер уже активирован.", "success")
 else:
  flash("Эта заявка больше не ожидает оплаты. Если это ошибка, обратись к администратору.", "error")
 return redirect(url_for("game_payment",pid=pid))

@app.route("/admin/game-purchase/<int:pid>/confirm",methods=["POST"])
def admin_confirm_game_purchase(pid):
 if not is_admin(): abort(403)
 purchase=db.session.get(GamePurchase,pid)
 if not purchase: abort(404)
 if purchase.status=="awaiting_review":
  state=game_state_for(purchase.user); state.autoclicker=True; purchase.status="active"; db.session.commit()
  # Telegram-уведомление о заказе отключено.
 flash("Автокликер активирован." if purchase.status=="active" else "Сначала клиент должен сообщить об оплате.","success" if purchase.status=="active" else "error")
 return redirect(url_for("admin_orders"))

@app.route("/admin/game-purchase/<int:pid>/reject",methods=["POST"])
def admin_reject_game_purchase(pid):
 if not is_admin(): abort(403)
 purchase=db.session.get(GamePurchase,pid)
 if purchase and purchase.status in ("awaiting_payment","awaiting_review"):
  purchase.status="rejected"; db.session.commit()
 return redirect(url_for("admin_orders"))


@app.route("/support/send",methods=["POST"])
def support_send():
 message=request.form.get("message","").strip()
 if current_user.is_authenticated:
  nickname=current_user.nickname
  email=current_user.email
  user_id=current_user.id
 else:
  nickname=request.form.get("nickname","").strip()[:80]
  email=request.form.get("email","").strip()[:160]
  user_id=None
 if len(message)<3 or len(message)>2000:
  flash("Сообщение должно содержать от 3 до 2000 символов.","error")
  return redirect(request.referrer or url_for("index"))
 if not current_user.is_authenticated and (len(nickname)<2 or "@" not in email):
  flash("Укажи имя и корректный email, чтобы поддержка могла ответить.","error")
  return redirect(request.referrer or url_for("index"))
 item=SupportMessage(user_id=user_id,nickname=nickname,email=email,message=message)
 db.session.add(item)
 try:
  db.session.commit()
 except Exception:
  db.session.rollback()
  app.logger.exception("Could not save support message")
  flash("Не удалось отправить сообщение. Попробуй ещё раз.","error")
  return redirect(request.referrer or url_for("index"))
 flash("Сообщение отправлено в поддержку. Мы увидим его в панели администратора.","success")
 return redirect(request.referrer or url_for("index"))

@app.route("/admin/support/<int:mid>/reply",methods=["POST"])
def admin_reply_support(mid):
 if not is_admin(): abort(403)
 item=db.session.get(SupportMessage,mid)
 if not item: abort(404)
 reply=request.form.get("reply","").strip()
 if len(reply)<1 or len(reply)>4000:
  flash("Ответ должен содержать от 1 до 4000 символов.","error")
  return redirect(url_for("admin_support"))
 item.reply=reply
 item.replied_at=datetime.utcnow()
 item.status="closed"
 try:
  db.session.commit()
 except Exception:
  db.session.rollback()
  app.logger.exception("Could not save support reply for message %s",mid)
  flash("Не удалось сохранить ответ. Попробуй ещё раз.","error")
  return redirect(url_for("admin_support"))
 flash("Ответ сохранён для клиента в разделе «Мои вопросы». Сообщения в Telegram не отправляются.","success")
 return redirect(url_for("admin_support"))

@app.route("/support/my")
@login_required
def my_support():
 messages=SupportMessage.query.filter_by(user_id=current_user.id).order_by(SupportMessage.created_at.desc()).all()
 return render_template("my_support.html",support_messages=messages)

@app.route("/admin/support/<int:mid>/close",methods=["POST"])
def admin_close_support(mid):
 if not is_admin(): abort(403)
 item=db.session.get(SupportMessage,mid)
 if not item: abort(404)
 item.status="closed"
 db.session.commit()
 flash("Обращение отмечено как обработанное.","success")
 return redirect(url_for("admin_support"))

@app.route("/admin/game-contest/award",methods=["POST"])
def admin_award_game_contest():
 if not is_admin(): abort(403)
 campaign=get_game_campaign()
 now=datetime.utcnow()
 if now < campaign.end_at:
  flash("Акция ещё продолжается. Победителя можно назначить после завершения таймера.","error")
  return redirect(url_for("admin_orders"))
 if campaign.winner_user_id or campaign.prize_order_id:
  flash("Победитель акции уже назначен.","error")
  return redirect(url_for("admin_orders"))
 winner=User.query.join(GameState,GameState.user_id==User.id).order_by(GameState.contest_points.desc(),User.nickname.asc()).first()
 if not winner:
  flash("Нет участников — годовую подписку пока некому выдать.","error")
  return redirect(url_for("admin_orders"))
 state=GameState.query.filter_by(user_id=winner.id).first()
 if not state or state.contest_points<=0:
  flash("Нет участника с набранными очками.","error")
  return redirect(url_for("admin_orders"))
 prize=Order(user_id=winner.id,nickname=winner.nickname,email=winner.email,tariff_key="12",amount=0,payment_method="game",status="awaiting_review",requested_days=365)
 db.session.add(prize)
 db.session.flush()
 campaign.winner_user_id=winner.id
 campaign.prize_order_id=prize.id
 db.session.commit()
 # Telegram-уведомление о заказе отключено.
 flash(f"Победитель: {winner.nickname} ({state.contest_points} очков). Заказ на годовую подписку создан; подтверди его в списке заказов для выдачи доступа.","success")
 return redirect(url_for("admin_orders"))

@app.route("/admin/login",methods=["GET","POST"])
@limiter.limit("5 per minute",methods=["POST"])
def admin_login():
 admin_username=os.getenv("ADMIN_USERNAME","").strip()
 admin_password=os.getenv("ADMIN_PASSWORD","")
 if not admin_username or not admin_password:
  abort(503,description="Admin credentials are not configured securely.")
 if request.method=="POST" and secrets.compare_digest(request.form.get("username","").strip().casefold(),admin_username.casefold()) and secrets.compare_digest(request.form.get("password",""),admin_password):
  session.clear(); session["flankadmin"]=True; session.permanent=True
  return redirect(url_for("admin_support"))
 elif request.method=="POST": flash("Неверные данные администратора.","error")
 return render_template("admin_login.html")
@app.route("/admin")
@app.route("/admin/orders")
def admin_orders():
 if not is_admin(): return redirect(url_for("admin_login"))
 return redirect(url_for("admin_support"))
@app.route("/admin/contacts")
def admin_contacts():
 if not is_admin(): return redirect(url_for("admin_login"))
 contacts={x.telegram_id:x.username for x in TelegramContact.query.all()}
 ids={x.telegram_id for x in BotVisitor.query.all()} | set(contacts)
 linked={x.telegram_id:x.user_id for x in TelegramAccount.query.all()}
 ids.update(linked)
 orders={}
 for o in Order.query.filter(Order.telegram_id.isnot(None)).order_by(Order.id.desc()).all():
  if o.telegram_id and o.telegram_id.isdigit(): orders.setdefault(o.telegram_id,o.user_id)
 ids.update(orders)
 users={u.id:u for u in User.query.all()}
 telegram_users={u.email:u for u in users.values() if u.email and u.email.endswith("@telegram.flankvpn.local")}
 active_order_users={uid for (uid,) in db.session.query(Order.user_id).filter(Order.status=="active").distinct().all()}
 pending_order_users={uid for (uid,) in db.session.query(Order.user_id).filter(Order.status.in_(("awaiting_payment","awaiting_review","processing"))).distinct().all()}
 rows=[]
 seen=set()
 def real_email(u):
  return u.email if u and u.email and not u.email.endswith("@telegram.flankvpn.local") else None
 now=datetime.utcnow()
 def subscription_info(u):
  expiry=u.subscription_expires_at if u else None
  if expiry is None:
   if u and (u.h1_client_name or u.h1_subscription_url or u.id in active_order_users):
    label="VPN оформлен — срок неизвестен"
   elif u and u.id in pending_order_users:
    label="VPN пока не активирован — заказ ожидает оплаты или выдачи"
   else:
    label="VPN не оформлен"
   return dict(subscription_remaining=label,subscription_until=None,subscription_state="unknown")
  remaining=(expiry-now).total_seconds()
  until=(expiry+timedelta(hours=3)).strftime("%d.%m.%Y %H:%M")+" МСК"
  if remaining<=0:
   return dict(subscription_remaining="Подписка истекла",subscription_until=until,subscription_state="expired")
  days,seconds=divmod(int(remaining),86400)
  hours,seconds=divmod(seconds,3600)
  minutes=seconds//60
  label=f"{days} дн. {hours} ч." if days else (f"{hours} ч. {minutes} мин." if hours else (f"{minutes} мин." if minutes else "Менее 1 мин."))
  return dict(subscription_remaining=label,subscription_until=until,subscription_state="ending" if remaining<=86400 else "active")
 for tid in sorted(ids):
  if not tid or not tid.isdigit(): continue
  uid=linked.get(tid,orders.get(tid))
  u=users.get(uid) or telegram_users.get("telegram_"+tid+"@telegram.flankvpn.local")
  if u: seen.add(u.id)
  rows.append(dict(tid=tid,username=contacts.get(tid),email=real_email(u),**subscription_info(u)))
 for uid,u in users.items():
  if uid not in seen and real_email(u):
   rows.append(dict(tid=None,username=None,email=real_email(u),**subscription_info(u)))
 rows.sort(key=lambda row:(not bool(row["username"]),not bool(row["email"]),(row["username"] or row["email"] or "").casefold()))
 return render_template("admin_contacts.html",rows=rows)

@app.route("/admin/subscriptions",methods=["GET","POST"])
@limiter.limit("10 per minute",methods=["POST"])
def admin_generate_subscription():
 if not is_admin(): return redirect(url_for("admin_login"))
 if request.method=="POST":
  try:
   days=int(request.form.get("days",""))
   devices=int(request.form.get("devices",""))
   if not 1<=days<=36500 or not 1<=devices<=2147483647: raise ValueError()
  except (ValueError,TypeError):
   flash("Укажи от 1 до 36500 дней и положительное количество устройств.","error")
   return redirect(url_for("admin_generate_subscription"))
  nonce=request.form.get("nonce","")
  expected=session.pop("admin_generate_nonce","")
  if not expected or not secrets.compare_digest(nonce,expected):
   flash("Форма уже отправлена или устарела. Проверь список подписок.","error")
   return redirect(url_for("admin_generate_subscription"))
  suffix=secrets.token_hex(12)
  user=User(nickname="manual_"+suffix,email="manual_"+suffix+"@telegram.flankvpn.local",password_hash=generate_password_hash(secrets.token_urlsafe(48)))
  db.session.add(user); db.session.flush()
  order=Order(user_id=user.id,nickname=user.nickname,email="",tariff_key="1",amount=0,payment_method="admin",status="processing",requested_days=days,requested_devices=devices,traffic_limit_gb=0)
  db.session.add(order); db.session.commit()
  oid=order.id
  try:
   provision(order)
   flash("Подписка создана. Скопируй ссылку из списка ниже.","success")
  except Exception:
   db.session.rollback()
   order=db.session.get(Order,oid)
   if order and order.status!="active":
    order.status="error"; order.error_message="Ошибка H1Cloud. Проверь состояние клиента в панели перед повторной выдачей."; db.session.commit()
   app.logger.exception("Manual subscription generation failed order %s",oid)
   flash("Не удалось подтвердить создание подписки. Проверь H1Cloud и запись в истории.","error")
  return redirect(url_for("admin_generate_subscription"))
 nonce=secrets.token_urlsafe(24)
 session["admin_generate_nonce"]=nonce
 orders=Order.query.filter_by(payment_method="admin").order_by(Order.id.desc()).limit(100).all()
 return render_template("admin_subscriptions.html",orders=orders,nonce=nonce)

@app.route("/admin/subscriptions/<int:oid>/qr.png")
def admin_generated_qr(oid):
 if not is_admin(): abort(403)
 order=db.session.get(Order,oid)
 if not order or order.payment_method!="admin" or order.status!="active" or not order.subscription_url: abort(404)
 output=io.BytesIO()
 qrcode.make(order.subscription_url).save(output,format="PNG")
 output.seek(0)
 response=send_file(output,mimetype="image/png",max_age=0)
 response.headers["Cache-Control"]="private, no-store"
 return response

@app.route("/admin/business")
def admin_business():
 if not is_admin(): return redirect(url_for("admin_login"))
 business_requests=BusinessRequest.query.order_by(BusinessRequest.created_at.desc()).all()
 return render_template("admin_business.html",business_requests=business_requests)

def finance_occurrences(expense,first,last):
 from calendar import monthrange
 start=expense.start_date
 last=min(last,expense.end_date) if expense.end_date else last
 if last<start or last<first: return 0
 if expense.interval_unit=="once": return int(first<=start<=last)
 step=expense.interval_count
 if expense.interval_unit in ("day","week"):
  step*=7 if expense.interval_unit=="week" else 1
  lo=max(0,((first-start).days+step-1)//step)
  hi=(last-start).days//step
  return max(0,hi-lo+1)
 step*=12 if expense.interval_unit=="year" else 1
 def occurrence(n):
  month=start.year*12+start.month-1+n*step
  year,m=divmod(month,12); m+=1
  return start.replace(year=year,month=m,day=min(start.day,monthrange(year,m)[1]))
 lo=max(0,((first.year-start.year)*12+first.month-start.month)//step)
 hi=max(0,((last.year-start.year)*12+last.month-start.month)//step)
 if occurrence(lo)<first: lo+=1
 if occurrence(hi)>last: hi-=1
 return max(0,hi-lo+1)

@app.route("/admin/finance",methods=["GET","POST"])
def admin_finance():
 from datetime import date
 from decimal import Decimal, InvalidOperation
 if not is_admin(): return redirect(url_for("admin_login"))
 today=(datetime.utcnow()+timedelta(hours=3)).date()
 try:
  first=date.fromisoformat(request.values.get("first") or today.replace(day=1).isoformat())
  last=date.fromisoformat(request.values.get("last") or today.isoformat())
  if last<first or (last-first).days>36600: raise ValueError()
 except ValueError:
  flash("Проверь даты периода.","error")
  return redirect(url_for("admin_finance"))
 if request.method=="POST":
  try:
   action=request.form.get("action","add")
   if action=="delete":
    item=db.session.get(FinanceExpense,int(request.form.get("id","0")))
    if item: db.session.delete(item)
   elif action in ("add","edit"):
    title=(request.form.get("title") or "").strip()
    amount=Decimal(request.form.get("amount","").replace(",","."))
    start=date.fromisoformat(request.form.get("start_date",""))
    end=date.fromisoformat(request.form["end_date"]) if request.form.get("end_date") else None
    unit=request.form.get("interval_unit","once")
    step=int(request.form.get("interval_count","1"))
    if not title or len(title)>160 or not amount.is_finite() or not 0<amount<=1000000000 or amount!=amount.quantize(Decimal("0.01")) or unit not in ("once","day","week","month","year") or not 1<=step<=36500 or (end and end<start): raise ValueError()
    item=db.session.get(FinanceExpense,int(request.form.get("id","0"))) if action=="edit" else FinanceExpense()
    if not item: raise ValueError()
    item.title=title; item.kopecks=int(amount*100); item.start_date=start; item.end_date=end; item.interval_unit=unit; item.interval_count=step
    db.session.add(item)
   else: raise ValueError()
   db.session.commit()
   flash("Изменения сохранены.","success")
  except (ValueError,InvalidOperation,OverflowError):
   db.session.rollback(); flash("Проверь сумму, даты и периодичность.","error")
  return redirect(url_for("admin_finance",first=first.isoformat(),last=last.isoformat()))
 rows=FinanceExpense.query.order_by(FinanceExpense.start_date.desc(),FinanceExpense.id.desc()).all()
 details=[(e,finance_occurrences(e,first,last)) for e in rows]
 costs=sum(e.kopecks*n for e,n in details)
 begin=datetime.combine(first,datetime.min.time())-timedelta(hours=3)
 finish=datetime.combine(last+timedelta(days=1),datetime.min.time())-timedelta(hours=3)
 orders=Order.query.filter(Order.status=="active",Order.amount>0,Order.created_at>=begin,Order.created_at<finish)
 revenue=int(orders.with_entities(func.sum(Order.amount)).scalar() or 0)*100
 actual_costs=sum(e.kopecks*finance_occurrences(e,first,min(last,today)) for e in rows)
 return render_template("admin_finance.html",first=first,last=last,today=today,details=details,costs=costs,revenue=revenue,actual_costs=actual_costs,net=revenue-costs,actual_net=revenue-actual_costs,order_count=orders.count())

@app.route("/admin/statistics")
def admin_statistics():
 if not is_admin(): return redirect(url_for("admin_login"))
 now=datetime.utcnow()
 today=now.replace(hour=0,minute=0,second=0,microsecond=0)
 visits=SiteVisit.query.count()
 paid=Order.query.filter(Order.status=="active",Order.amount>0,Order.tariff_key!="trial")
 trials=Order.query.filter_by(status="active",tariff_key="trial")
 buyers=paid.with_entities(func.count(func.distinct(Order.user_id))).scalar() or 0
 purchases=paid.count()
 first_visit=db.session.query(func.min(SiteVisit.created_at)).scalar()
 stats={"visits":visits,"today":SiteVisit.query.filter(SiteVisit.created_at>=today).count(),
 "week":SiteVisit.query.filter(SiteVisit.created_at>=today-timedelta(days=6)).count(),
 "users":User.query.count(),"trials":trials.count(),"purchases":purchases,"buyers":buyers,
 "renewals":max(0,purchases-buyers),"revenue":paid.with_entities(func.sum(Order.amount)).scalar() or 0,
 "active":User.query.filter(User.subscription_expires_at>now).count(),
 "expired":User.query.filter(User.subscription_expires_at<=now).count()}
 # Historical orders and new session counts are not a comparable cohort.
 # Show only orders created since tracking began as a rough ratio, not attribution.
 recent_buyers=paid.filter(Order.created_at>=first_visit).with_entities(func.count(func.distinct(Order.user_id))).scalar() if first_visit else 0
 stats["bot_users"]=BotVisitor.query.count()
 stats["bot_site_visits"]=BotSiteVisit.query.count()
 stats["ratio"]=round(100*(recent_buyers or 0)/visits,1) if visits else None
 period=request.args.get("period","7")
 if period not in ("1","7","30","all"): period="7"
 source=request.args.get("source","all")
 if source not in ("all","website","telegram"): source="all"
 cohort=FunnelSession.query
 if period!="all": cohort=cohort.filter(FunnelSession.created_at>=now-timedelta(days=int(period)))
 if source!="all": cohort=cohort.filter_by(source=source)
 ids=cohort.with_entities(FunnelSession.id).subquery()
 events=db.session.query(FunnelEvent.stage,func.count()).filter(FunnelEvent.session_id.in_(db.session.query(ids.c.id))).group_by(FunnelEvent.stage).all()
 counts=dict(events)
 paid_sessions=db.session.query(func.count(func.distinct(FunnelOrder.session_id))).join(Order,Order.id==FunnelOrder.order_id).filter(FunnelOrder.session_id.in_(db.session.query(ids.c.id)),Order.status=="active",Order.amount>0).scalar() or 0
 counts["purchase"]=paid_sessions
 total=cohort.count()
 # Compare only sessions that reached the prerequisite stage.
 steps=[("register","verify","Открыли регистрацию → подтверждение почты"),("verify","registered","Подтверждение почты → аккаунт создан"),("registered","trial_active","Регистрация → пробная подписка"),("checkout","payment","Заказ → страница оплаты"),("payment","purchase","Страница оплаты → покупка")]
 losses=[]
 for a,b,label in steps:
  base_ids=db.session.query(FunnelEvent.session_id).filter(FunnelEvent.stage==a,FunnelEvent.session_id.in_(db.session.query(ids.c.id))).subquery()
  base=db.session.query(func.count()).select_from(base_ids).scalar() or 0
  if b=="purchase":
   done=db.session.query(func.count(func.distinct(FunnelOrder.session_id))).join(Order,Order.id==FunnelOrder.order_id).filter(FunnelOrder.session_id.in_(db.session.query(base_ids.c.session_id)),Order.status=="active",Order.amount>0).scalar() or 0
  else:
   done=FunnelEvent.query.filter(FunnelEvent.stage==b,FunnelEvent.session_id.in_(db.session.query(base_ids.c.session_id))).count()
  losses.append(dict(label=label,base=base,done=done,lost=base-done,rate=round(100*(base-done)/base,1) if base else None))
 return render_template("admin_statistics.html",stats=stats,first_visit=first_visit,counts=counts,total=total,losses=losses,period=period,source=source)

@app.route("/admin/support")
def admin_support():
 if not is_admin(): return redirect(url_for("admin_login"))
 support_messages=SupportMessage.query.order_by(SupportMessage.created_at.desc()).all()
 return render_template("admin_support.html",support_messages=support_messages)

def extract_subscription_expiry(client_data):
 """Parse common expiry fields from H1 client-info responses."""
 if not isinstance(client_data,dict): return None
 keys=("expire_at","expires_at","expiration","expiry","expire","expiry_time","expireTime","expiration_date","end_date","valid_until")
 value=next((client_data.get(key) for key in keys if client_data.get(key) not in (None,"",0,"0")),None)
 if value is None:
  for nested_key in ("client","data","subscription"):
   nested=client_data.get(nested_key)
   if isinstance(nested,dict):
    parsed=extract_subscription_expiry(nested)
    if parsed: return parsed
  return None
 try:
  if isinstance(value,(int,float)) or (isinstance(value,str) and value.strip().replace(".","",1).isdigit()):
   stamp=float(value)
   if stamp<1000000000: return None
   if stamp>100000000000: stamp/=1000
   return datetime.utcfromtimestamp(stamp)
  raw=str(value).strip().replace("Z","+00:00")
  parsed=datetime.fromisoformat(raw)
  if parsed.tzinfo:
   from datetime import timezone
   parsed=parsed.astimezone(timezone.utc).replace(tzinfo=None)
  return parsed
 except (ValueError,TypeError,OverflowError,OSError):
  return None

def send_subscription_notice_email(user, expiry, days_left):
 api_key=os.getenv("RESEND_API_KEY","").strip()
 sender=os.getenv("RESEND_FROM_EMAIL","").strip()
 if not api_key or not sender or not user.email or user.email.endswith("@telegram.flankvpn.local"):
  app.logger.warning("Subscription notice email skipped: check Resend settings and customer email for user %s",user.id)
  return False
 hourly=-124<=days_left<=-101
 expired=days_left==0
 if hourly:
  hours=-days_left-100
  subject=f"FlankVPN — до окончания подписки менее {hours} ч."
  headline=f"Осталось менее {hours} ч."
  detail=f"Твоя подписка FlankVPN заканчивается {(expiry+timedelta(hours=3)).strftime('%d.%m.%Y %H:%M')} (МСК)."
  status="Подписка скоро закончится"
  remaining=f"Менее {hours} ч."
  action_label="Продлить подписку"
 elif expired:
  subject="FlankVPN — подписка закончилась"
  headline="Подписка истекла"
  detail=f"Срок действия твоей подписки закончился {expiry.strftime('%d.%m.%Y')}."
  status="Доступ приостановлен"
  remaining="0 дней"
  action_label="Продлить подписку"
 else:
  subject=f"FlankVPN — до окончания подписки осталось {days_left} дн."
  headline=f"Осталось {days_left} дн."
  detail=f"Твоя подписка FlankVPN заканчивается {expiry.strftime('%d.%m.%Y')}."
  status="Подписка скоро закончится"
  remaining=f"{days_left} дн."
  action_label="Продлить заранее"
 name=escape(user.nickname or "друг")
 tariffs_url="https://flankvpn.ru/tariffs"
 cabinet_url="https://flankvpn.ru/dashboard"
 support_url="https://flankvpn.ru/support"
 bot_url="https://t.me/flankvpn_bot"
 promo=PromoCode.query.filter_by(code="KOTIK",active=True).first()
 promo_text=""
 if promo and 1<=promo.discount_percent<=90 and (not promo.expires_at or promo.expires_at>=datetime.utcnow()) and not PromoCodeRedemption.query.filter_by(user_id=user.id,promo_code_id=promo.id).first() and (promo.usage_limit is None or PromoCodeRedemption.query.filter_by(promo_code_id=promo.id).count()<promo.usage_limit):
  promo_text=f"🐱 Котик дарит скидку {promo.discount_percent}% на продление обычного тарифа! Введи KOTIK при оплате на сайте или в боте. Промокод действует один раз."
 promo_html=f'<div style="background:#f1faf6;border:1px solid #cce5d8;border-radius:12px;padding:16px;margin:0 0 18px;color:#171a18"><strong>{escape(promo_text)}</strong></div>' if promo_text else ""
 html_body=f"""
 <!doctype html><html lang="ru"><body style="margin:0;padding:0;background:#f4f5f3;color:#171a18;font-family:Arial,Helvetica,sans-serif">
 <div style="max-width:600px;margin:0 auto;padding:30px 14px">
  <div style="padding:0 4px 18px;font-size:17px;font-weight:800;letter-spacing:2px;color:#171a18">FLANKVPN</div>
  <div style="background:#fff;border:1px solid #dedfd9;border-radius:22px;overflow:hidden">
   <div style="padding:30px 28px 24px">
    <div style="font-size:11px;letter-spacing:2.5px;font-weight:700;color:#707a73">ТВОЙ ДОСТУП</div>
    <h1 style="margin:12px 0 10px;font-size:30px;line-height:1.15;color:#171a18">{headline}</h1>
    <p style="margin:0;font-size:16px;line-height:1.6;color:#59635d">Привет, {name}! {detail}</p>
   </div>
   <div style="margin:0 28px;padding:18px 20px;background:#f7f8f6;border:1px solid #e2e4df;border-radius:16px">
    <div style="font-size:12px;letter-spacing:1.5px;color:#737d76;font-weight:700">СТАТУС ПОДПИСКИ</div>
    <div style="margin-top:8px;font-size:20px;font-weight:700;color:#171a18">{status}</div>
    <div style="margin-top:12px;font-size:14px;color:#59635d">Осталось: <strong style="color:#171a18">{remaining}</strong></div>
    <div style="margin-top:5px;font-size:14px;color:#59635d">Дата окончания: <strong style="color:#171a18">{expiry.strftime('%d.%m.%Y')}</strong></div>
   </div>
   <div style="padding:24px 28px 30px">
    <p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:#59635d">Продление добавляется к твоей текущей подписке. Используй тот же аккаунт FlankVPN — повторно устанавливать приложение и добавлять новую ссылку не нужно.</p>
    {promo_html}
    <a href="{tariffs_url}" style="display:block;text-align:center;padding:16px 18px;border-radius:999px;background:#171a18;color:#fff;text-decoration:none;font-weight:700;font-size:15px">{action_label}</a>
    <p style="margin:22px 0 8px;font-size:14px;font-weight:700;color:#171a18">Нужна помощь?</p>
    <p style="margin:0;font-size:14px;line-height:1.7;color:#59635d">Telegram: <a href="{bot_url}" style="color:#171a18">@flankvpn_bot</a><br>Поддержка: <a href="{support_url}" style="color:#171a18">написать нам на сайте</a><br>Личный кабинет: <a href="{cabinet_url}" style="color:#171a18">flankvpn.ru/dashboard</a></p>
   </div>
  </div>
  <p style="margin:18px 4px 0;font-size:12px;line-height:1.6;color:#858d87">Это автоматическое письмо FlankVPN о состоянии подписки. Если ты уже продлил доступ, просто дождись обновления статуса.</p>
 </div></body></html>
 """
 text_body=(f"FlankVPN: {headline}. Привет, {user.nickname}! {detail} Осталось: {remaining}. Продлить: {tariffs_url}. Telegram: {bot_url}. Поддержка: {support_url}")
 if promo_text: text_body+=" "+promo_text
 try:
  response=requests.post("https://api.resend.com/emails",
   headers={"Authorization":"Bearer "+api_key,"Content-Type":"application/json",
    "Idempotency-Key":f"flankvpn-subscription-notice-{user.id}-{expiry.date().isoformat()}-{days_left}"},
   json={"from":sender,"to":[user.email],"subject":subject,"html":html_body,"text":text_body},timeout=15)
  response.raise_for_status()
  return True
 except Exception:
  app.logger.exception("Failed to send subscription notice email for user %s at %s days",user.id,days_left)
  return False

def send_subscription_notice_telegram(chat_id, user, expiry, days_left):
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 if not token or not chat_id: return False
 date_msk=(expiry+timedelta(hours=3)).strftime("%d.%m.%Y, %H:%M")
 titles={7:"🐱 Котик напоминает о подписке",5:"🐾 Осталось 5 дней",3:"🐱 Котик начинает переживать",1:"⏳ Остались сутки",-3:"🐱 Котик волнуется: осталось 3 часа",-1:"⚠️ Остался всего час!"}
 if -124<=days_left<=-101:
  hours=-days_left-100
  message=f"⏳ <b>Твоя подписка FlankVPN заканчивается!</b>\n\nОсталось менее {hours} ч. До {date_msk} (МСК).\n\nЧтобы интернет продолжал работать без перерыва, выбери подходящий тариф и продли доступ. Повторно подключать VPN не нужно."
 elif days_left in titles or days_left>0:
  message=f"<b>{titles.get(days_left,'🐱 Котик напоминает о подписке')}</b>\n\nТвой доступ к FlankVPN закончится {date_msk} (МСК).\n\nПродли подписку, чтобы оставаться на связи без перерывов."
 else:
  message=f"😿 <b>Котик ждёт твоего возвращения!</b>\n\nПодписка FlankVPN закончилась {date_msk} (МСК).\n\nПродли её, чтобы снова подключиться."
 promo=PromoCode.query.filter_by(code="KOTIK",active=True).first()
 if promo and (not promo.expires_at or promo.expires_at>=datetime.utcnow()):
  used=PromoCodeRedemption.query.filter_by(user_id=user.id,promo_code_id=promo.id).first()
  if not used and (promo.usage_limit is None or PromoCodeRedemption.query.filter_by(promo_code_id=promo.id).count()<promo.usage_limit):
   message+=f"\n\n🎁 Скидка <b>{promo.discount_percent}%</b> на продление обычного тарифа на сайте или в боте. Промокод: <code>KOTIK</code> (один раз)."
 try:
  response=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",
   json={"chat_id":str(chat_id),"text":message,
    "parse_mode":"HTML",
    "reply_markup":{"inline_keyboard":[[{"text":"🛒 Продлить подписку","callback_data":"show_tariffs"}],[{"text":"🎁 +10 дней за друга","callback_data":"invite_friend"}],[{"text":"👤 Личный кабинет","callback_data":"my_subscription"},{"text":"💬 Поддержка","callback_data":"support_info"}]]},
    "disable_web_page_preview":True},timeout=12)
  response.raise_for_status()
  return bool(response.json().get("ok"))
 except Exception:
  app.logger.exception("Failed to send subscription notice Telegram for user %s at %s days",user.id,days_left)
  return False

from threading import Lock
_subscription_notice_lock=Lock()

def subscription_notice_stage(remaining):
 if remaining<=0: return 0
 if remaining<=86400: return -100-max(1,min(24,int((remaining+3599.999999)//3600)))
 if remaining<=259200: return 3
 if remaining<=432000: return 5
 if remaining<=604800: return 7
 return None

def subscription_notice_for_user(user):
 sent_email=0; sent_telegram=0; failed=0
 with _subscription_notice_lock:
  db.session.refresh(user)
  expiry=user.subscription_expires_at
  if not expiry: return (0,0,0)
  remaining=(expiry-datetime.utcnow()).total_seconds()
  if remaining<=-86400: return (0,0,0)
  stage=subscription_notice_stage(remaining)
  if stage is None: return (0,0,0)
  key=expiry.date().isoformat()
  linked=TelegramAccount.query.filter_by(user_id=user.id).first()
  chat_id=linked.telegram_id if linked else None
  if not chat_id:
   order=Order.query.filter_by(user_id=user.id,status="active").filter(Order.telegram_id.isnot(None)).order_by(Order.created_at.desc(),Order.id.desc()).first()
   chat_id=order.telegram_id if order else None
  if not chat_id and user.email and user.email.startswith("telegram_") and user.email.endswith("@telegram.flankvpn.local"):
   candidate=user.email[len("telegram_"):].split("@",1)[0]
   if candidate.isascii() and candidate.isdigit(): chat_id=candidate
  for channel,recipient in (("email",user.email if user.email and not user.email.endswith("@telegram.flankvpn.local") else None),("telegram",chat_id)):
   if not recipient: continue
   try:
    db.session.refresh(user)
    if user.subscription_expires_at!=expiry: break
    if SubscriptionNotice.query.filter_by(user_id=user.id,expiry_date=key,days_left=stage,channel=channel).first(): continue
    ok=send_subscription_notice_email(user,expiry,stage) if channel=="email" else send_subscription_notice_telegram(recipient,user,expiry,stage)
    if ok:
     db.session.add(SubscriptionNotice(user_id=user.id,expiry_date=key,days_left=stage,channel=channel))
     db.session.commit()
     if channel=="email": sent_email+=1
     else: sent_telegram+=1
    else:
     failed+=1
     db.session.rollback()
   except Exception as exc:
    db.session.rollback()
    failed+=1
    app.logger.warning("Subscription reminder failed user=%s channel=%s stage=%s error=%s",user.id,channel,stage,type(exc).__name__)
 return sent_email,sent_telegram,failed

@app.route("/internal/subscription-reminders",methods=["POST"])
@csrf.exempt
def subscription_reminders():
 expected=os.getenv("SUBSCRIPTION_REMINDER_SECRET","").strip()
 supplied=request.headers.get("X-Reminder-Secret","").strip()
 if not expected or not supplied or not secrets.compare_digest(expected,supplied):
  abort(403)
 today=datetime.utcnow().date()
 users=User.query.filter(User.h1_client_name.isnot(None)).all()
 sent_email=0; sent_telegram=0; skipped=0
 for user in users:
  try:
   expiry=user.subscription_expires_at
   base=os.getenv("H1_API_BASE","").rstrip("/")
   token=os.getenv("H1_API_TOKEN","").strip()
   if base and token and user.h1_client_name:
    try:
     response=requests.get(base+"/info",headers={"Authorization":"Bearer "+token},
      params={"name":user.h1_client_name},timeout=12)
     response.raise_for_status()
     data=response.json()
     remote_expiry=extract_subscription_expiry(data.get("client",data))
     if remote_expiry:
      expiry=remote_expiry
      user.subscription_expires_at=remote_expiry
    except Exception:
     app.logger.warning("Could not refresh H1 expiry for user %s; using stored date",user.id,exc_info=True)
   if not expiry:
    latest=Order.query.filter_by(user_id=user.id,status="active").order_by(Order.created_at.desc()).first()
    if latest:
     tariff=TARIFFS.get(latest.tariff_key,{})
     days=int(latest.requested_days or (10 if latest.tariff_key=="trial" and latest.amount>0 else tariff.get("days",tariff.get("months",0)*30)))
     if latest.created_at and days>0:
      expiry=latest.created_at+timedelta(days=days)
      user.subscription_expires_at=expiry
   if not expiry:
    skipped+=1
    continue
   db.session.commit()
   e,t,f=subscription_notice_for_user(user)
   sent_email+=e; sent_telegram+=t
   if not (e or t): skipped+=1
  except Exception:
   db.session.rollback()
   app.logger.exception("Subscription reminder processing failed for user %s",user.id)
 return {"ok":True,"checked":len(users),"email_sent":sent_email,"telegram_sent":sent_telegram,"skipped":skipped},200

@app.route("/sub/<token>",methods=["GET"])
def public_subscription(token):
 if len(token)!=43 or any(ch not in string.ascii_letters+string.digits+"-_" for ch in token): abort(404)
 public_url="https://flankvpn.ru/sub/"+token
 order=Order.query.filter_by(subscription_url=public_url,status="active").order_by(Order.id.desc()).first()
 if not order: abort(404)
 user=db.session.get(User,order.user_id)
 if not user: abort(404)
 import base64
 def encoded(value): return "base64:"+base64.b64encode(value.encode("utf-8")).decode("ascii")
 metadata={"profile-title":"FlankVPN","profile-description":encoded("FlankVPN — быстрый интернет. Управление подпиской на flankvpn.ru. Поддержка в Telegram."),"profile-web-page-url":"https://flankvpn.ru","homepage":"https://flankvpn.ru","support-url":"https://t.me/flankvpn_bot","profile-update-interval":"1","Cache-Control":"private, no-store","Referrer-Policy":"no-referrer"}
 expiry=user.subscription_expires_at
 if expiry and expiry<=datetime.utcnow():
  # Informational entries only: loopback endpoints cannot reach a VPN server.
  import base64
  labels=["Подписка закончилась","Продлить: flankvpn.ru","Поддержка: @flankvpn_bot"]
  entries=["vless://00000000-0000-4000-8000-000000000000@127.0.0.1:1?encryption=none&security=none&type=tcp#"+urllib.parse.quote(label,safe="") for label in labels]
  body=base64.b64encode("\n".join(entries).encode("utf-8"))
  notice=base64.b64encode("Подписка закончилась. Продлите её на flankvpn.ru.".encode("utf-8")).decode("ascii")
  return app.response_class(body,mimetype="text/plain",headers={**metadata,"subscription-userinfo":"upload=0; download=0; total=0; expire="+str(int((expiry-datetime(1970,1,1)).total_seconds())),"announce":"base64:"+notice,"Cache-Control":"private, no-store","Referrer-Policy":"no-referrer"})
 # Resolve the current provider subscription without changing the public client URL.
 def valid_upstream(value):
  try:
   parsed=urllib.parse.urlsplit(value)
   return bool(parsed.scheme=="https" and parsed.hostname and parsed.hostname.rstrip(".").lower()!="flankvpn.ru" and not parsed.username and not parsed.password and not parsed.fragment and (parsed.port is None or 0<parsed.port<=65535))
  except (ValueError,TypeError):
   return False
 upstream=(user.h1_subscription_url or "").strip()
 base=os.getenv("H1_API_BASE","").rstrip("/")
 api_token=os.getenv("H1_API_TOKEN","")
 if base and api_token and user.h1_client_name:
  try:
   with requests.get(base+"/info",headers={"Authorization":"Bearer "+api_token},params={"name":user.h1_client_name},timeout=(3,5),allow_redirects=False) as info:
    if info.status_code==200:
     data=info.json()
     client=data.get("client",data) if isinstance(data,dict) else {}
     if isinstance(client,dict):
      current=client.get("sub_url") or client.get("subscription_url")
      if not current and client.get("uuid") and os.getenv("H1_SUBSCRIPTION_BASE"):
       current=urllib.parse.urljoin(os.getenv("H1_SUBSCRIPTION_BASE").rstrip("/")+"/",str(client["uuid"]))
      if isinstance(current,str) and valid_upstream(current.strip()):
       upstream=current.strip()
  except (requests.RequestException,ValueError,TypeError):
   app.logger.warning("Provider subscription lookup failed for user %s",user.id)
 if not valid_upstream(upstream):
  app.logger.warning("Invalid provider subscription address for user %s",user.id)
  abort(502)
 # Preserve upstream format and forward client/device negotiation headers.
 forwarded={k:v for k,v in request.headers.items() if k.lower() in ("user-agent","accept","accept-language","x-app-version","x-device-locale","x-client","x-hwid","x-device-id","x-device-os","x-ver-os","x-device-model")}
 forwarded.setdefault("User-Agent","FlankVPN")
 forwarded.setdefault("Accept","*/*")
 if "format=" not in upstream: upstream+=("&" if "?" in upstream else "?")+"format=json"
 try:
  with requests.get(upstream,headers=forwarded,timeout=(5,20),stream=True,allow_redirects=False) as remote:
   if remote.status_code!=200: abort(502)
   chunks=[]; size=0
   for chunk in remote.iter_content(65536):
    size+=len(chunk)
    if size>4*1024*1024: abort(502)
    chunks.append(chunk)
   headers={k:v for k,v in remote.headers.items() if k.lower() in ("content-type","subscription-userinfo","profile-title","profile-update-interval","content-disposition","announce","announce-url")}
 except requests.exceptions.SSLError:
  app.logger.warning("Provider subscription TLS failure for user %s",user.id)
  abort(502)
 except requests.exceptions.ConnectionError:
  app.logger.warning("Provider subscription DNS or connection failure for user %s",user.id)
  abort(502)
 except requests.RequestException:
  app.logger.warning("Provider subscription request failed for user %s",user.id)
  abort(502)
 headers={k:v for k,v in headers.items() if k.lower() not in metadata and k.lower() not in ("announce","announce-url")}
 headers.update(metadata)
 if expiry and expiry-datetime.utcnow()<timedelta(days=1):
  headers["announce"]=encoded("Подписка закончится менее чем через сутки. Продлите её на flankvpn.ru.")
  headers["announce-url"]="https://flankvpn.ru"
 return app.response_class(b"".join(chunks),headers=headers)

def provision(o):
 if o.tariff_key=="trial":
  free_trial=(o.amount==0 and o.payment_method=="free" and o.requested_days==1 and not o.yookassa_payment_id)
  legacy_paid=(o.amount in (10,39,50) and bool(o.yookassa_payment_id))
  if not (free_trial or legacy_paid): raise RuntimeError("Некорректный пробный заказ.")
 base=os.getenv("H1_API_BASE","").rstrip("/"); token=os.getenv("H1_API_TOKEN","")
 if not base or not token: raise RuntimeError("Настройте H1_API_BASE и H1_API_TOKEN в переменных окружения.")
 h={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
 tariff={"title":"Ручная подписка","months":0} if o.payment_method=="admin" else TARIFFS[o.tariff_key]
 days=int(o.requested_days or (10 if o.tariff_key=="trial" and o.amount>0 else tariff.get("days",tariff["months"]*30)))
 device_limit=int(o.requested_devices) if o.payment_method=="admin" else max(1,min(3,int(getattr(o,"requested_devices",3) or 3)))
 traffic_limit_gb=max(0,min(1000,int(getattr(o,"traffic_limit_gb",0) or 0)))
 user=db.session.get(User,o.user_id)
 if not user: raise RuntimeError("Не найден аккаунт клиента для заказа.")
 # One H1 client per account. Include all remaining days when extending its term.
 now=datetime.utcnow()
 existing_expiry=user.subscription_expires_at
 remaining_days=max(0,int((existing_expiry-now).total_seconds()/86400+0.999999)) if existing_expiry and existing_expiry>now else 0
 total_days=days+remaining_days
 name=(user.h1_client_name or "").strip()
 if name:
  r=requests.patch(base+"/edit",headers=h,json={"name":name,"days":days,"traffic_limit_gb":traffic_limit_gb,"device_limit":device_limit},timeout=25)
  r.raise_for_status(); d=r.json()
  if d.get("ok") is False: raise RuntimeError(str(d))
 else:
  name="user_"+str(user.id)
  r=requests.post(base+"/create",headers=h,json={"name":name,"days":total_days,"traffic_limit_gb":traffic_limit_gb,"device_limit":device_limit},timeout=25)
  r.raise_for_status(); d=r.json()
  if d.get("ok") is False: raise RuntimeError(str(d))
 r=requests.get(base+"/info",headers=h,params={"name":name},timeout=25); r.raise_for_status(); c=r.json().get("client",r.json()); sub=c.get("sub_url") or c.get("subscription_url")
 if not sub and c.get("uuid") and os.getenv("H1_SUBSCRIPTION_BASE"): sub=urllib.parse.urljoin(os.getenv("H1_SUBSCRIPTION_BASE").rstrip("/")+"/",c["uuid"])
 if not sub: raise RuntimeError("H1 не вернула sub_url для клиента.")
 user.h1_client_name=name
 # Preserve the exact URL already issued to the client on renewal.
 previous=Order.query.filter(Order.user_id==user.id,Order.id!=o.id,Order.status=="active",Order.subscription_url.isnot(None)).order_by(Order.created_at.asc(),Order.id.asc()).first()
 issued_url=(previous.subscription_url or "").strip() if previous else ""
 # New subscriptions use a stable public proxy URL; legacy URLs remain unchanged.
 proxy_prefix="https://flankvpn.ru/sub/"
 proxied=issued_url.startswith(proxy_prefix)
 new_proxy=not issued_url and not user.h1_subscription_url and not existing_expiry
 canonical=(user.h1_subscription_url or "").strip() or sub.strip()
 if proxied or not issued_url and not user.h1_subscription_url:
  canonical=sub.strip()
 elif issued_url:
  canonical=issued_url
 user.h1_subscription_url=canonical
 # H1's reported expiry is authoritative; otherwise extend the stored expiry by the paid days.
 calculated_expiry=now+timedelta(days=total_days)
 remote_expiry=extract_subscription_expiry(c)
 user.subscription_expires_at=remote_expiry or calculated_expiry
 o.subscription_url=issued_url or (proxy_prefix+secrets.token_urlsafe(32) if new_proxy else (canonical if "format=" in canonical else canonical+("&" if "?" in canonical else "?")+"format=json"))
 o.status="active"; o.error_message=None; db.session.commit()
 event="Пробная подписка" if o.tariff_key=="trial" else ("Продление подписки" if existing_expiry else "Новая подписка")
 notify_admin_email(event,f"Заказ #{o.id}\nEmail: {o.email}\nТариф: {tariff.get('title',o.tariff_key)}\nСумма: {o.amount} RUB\nСрок до (UTC): {user.subscription_expires_at}","order-"+str(o.id))
@app.route("/admin/confirm/<int:oid>",methods=["POST"])
def confirm(oid):
 if not is_admin(): abort(403)
 o=db.session.get(Order,oid)
 if not o: abort(404)
 if o.status not in ("awaiting_review","error"): flash("Нельзя подтвердить заказ в этом статусе.","error"); return redirect(url_for("admin_orders"))
 try:
  o.status="processing"; db.session.commit(); provision(o)
  record_promo_redemption(o)
  award_referral_reward(o)
  email_sent=send_subscription_email(o) if o.email else False
  telegram_sent=False
  if o.telegram_id and o.subscription_url:
   bot_token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
   if bot_token:
    try:
     tg_title=TARIFFS.get(o.tariff_key,{}).get("title",o.tariff_key)
     tg_resp=requests.post("https://api.telegram.org/bot"+bot_token+"/sendMessage",json={"chat_id":o.telegram_id,"text":f"✅ Оплата заказа #{o.id} подтверждена! Твоя подписка FlankVPN готова.\n\nТариф: {tg_title}\nНик: {o.nickname}\nСсылка для подключения:\n{o.subscription_url}\n\nДобавь ссылку в совместимое VPN-приложение.","disable_web_page_preview":True},timeout=10)
     tg_resp.raise_for_status(); telegram_sent=bool(tg_resp.json().get("ok"))
    except Exception:
     app.logger.exception("Could not send subscription to Telegram for order %s",o.id)
  # Telegram-уведомление о заказе отключено.
  if telegram_sent or email_sent:
   flash("Доступ выдан, ссылка подписки отправлена клиенту.","success")
  else:
   flash("VPN-доступ создан, но сообщение со ссылкой клиенту не отправлено. Проверь токен Telegram и логи Render.","error")
 except Exception as e:
  db.session.rollback(); o=db.session.get(Order,oid); o.status="error"; o.error_message=str(e)[:400]; db.session.commit(); app.logger.exception("H1 API error")
  # Telegram-уведомление о заказе отключено.
 return redirect(url_for("admin_orders"))
@app.route("/admin/reject/<int:oid>",methods=["POST"])
def reject(oid):
 if not is_admin(): abort(403)
 o=db.session.get(Order,oid)
 if o and o.status=="awaiting_review": o.status="rejected"; db.session.commit()
 return redirect(url_for("admin_orders"))
with app.app_context():
 db.create_all()
 # Add new columns only when the target tables exist; never fail startup on schema inspection.
 with db.engine.begin() as conn:
  inspector=inspect(conn)
  if inspector.has_table(GameState.__tablename__):
   game_columns={column["name"] for column in inspector.get_columns(GameState.__tablename__)}
   if "contest_points" not in game_columns:
    conn.execute(text(f'ALTER TABLE "{GameState.__tablename__}" ADD COLUMN contest_points INTEGER NOT NULL DEFAULT 0'))
   if "redeem_count" not in game_columns:
    conn.execute(text(f'ALTER TABLE "{GameState.__tablename__}" ADD COLUMN redeem_count INTEGER NOT NULL DEFAULT 0'))
  support_table=SupportMessage.__tablename__
  if inspector.has_table(support_table):
   support_columns={column["name"] for column in inspector.get_columns(support_table)}
   if "reply" not in support_columns:
    conn.execute(text('ALTER TABLE "'+support_table+'" ADD COLUMN reply TEXT'))
   if "replied_at" not in support_columns:
    conn.execute(text('ALTER TABLE "'+support_table+'" ADD COLUMN replied_at TIMESTAMP'))
  user_table=User.__tablename__
  if inspector.has_table(user_table):
   user_columns={column["name"] for column in inspector.get_columns(user_table)}
   if "google_sub" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN google_sub VARCHAR(255)'))
   if "apple_sub" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN apple_sub VARCHAR(255)'))
   if "h1_client_name" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN h1_client_name VARCHAR(100)'))
   if "h1_subscription_url" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN h1_subscription_url TEXT'))
   conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ix_user_h1_client_name ON "'+user_table+'" (h1_client_name)'))
   if "subscription_expires_at" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN subscription_expires_at TIMESTAMP'))
   if "reminder_email_sent_for" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN reminder_email_sent_for VARCHAR(32)'))
   if "reminder_telegram_sent_for" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN reminder_telegram_sent_for VARCHAR(32)'))
   if "expiry_notice_telegram_sent_for" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN expiry_notice_telegram_sent_for VARCHAR(32)'))
   if "referral_code" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN referral_code VARCHAR(20)'))
   if "referred_by_user_id" not in user_columns:
    conn.execute(text('ALTER TABLE "'+user_table+'" ADD COLUMN referred_by_user_id INTEGER'))
   conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ix_user_referral_code ON "'+user_table+'" (referral_code)'))
   conn.execute(text('CREATE INDEX IF NOT EXISTS ix_user_referred_by_user_id ON "'+user_table+'" (referred_by_user_id)'))
  order_table=Order.__tablename__
  if inspector.has_table(order_table):
   order_columns={column["name"] for column in inspector.get_columns(order_table)}
   if "requested_days" not in order_columns:
    conn.execute(text(f'ALTER TABLE "{order_table}" ADD COLUMN requested_days INTEGER'))
   if "telegram_id" not in order_columns:
    conn.execute(text(f'ALTER TABLE "{order_table}" ADD COLUMN telegram_id VARCHAR(40)'))
   if "yookassa_payment_id" not in order_columns:
    conn.execute(text('ALTER TABLE "'+order_table+'" ADD COLUMN yookassa_payment_id VARCHAR(100)'))
   if "promo_code" not in order_columns:
    conn.execute(text('ALTER TABLE "'+order_table+'" ADD COLUMN promo_code VARCHAR(40)'))
   if "discount_percent" not in order_columns:
    conn.execute(text('ALTER TABLE "'+order_table+'" ADD COLUMN discount_percent INTEGER NOT NULL DEFAULT 0'))
   if "requested_devices" not in order_columns:
    conn.execute(text('ALTER TABLE "'+order_table+'" ADD COLUMN requested_devices INTEGER NOT NULL DEFAULT 3'))
   if "traffic_limit_gb" not in order_columns:
    conn.execute(text('ALTER TABLE "'+order_table+'" ADD COLUMN traffic_limit_gb INTEGER NOT NULL DEFAULT 0'))
  draft_table=TelegramCheckoutDraft.__tablename__
  if inspector.has_table(draft_table):
   draft_columns={column["name"] for column in inspector.get_columns(draft_table)}
   if "awaiting_promo" not in draft_columns: conn.execute(text('ALTER TABLE "'+draft_table+'" ADD COLUMN awaiting_promo BOOLEAN NOT NULL DEFAULT FALSE'))
   if "promo_code" not in draft_columns: conn.execute(text('ALTER TABLE "'+draft_table+'" ADD COLUMN promo_code VARCHAR(40)'))
 if not PromoCode.query.filter_by(code="BANYA").first():
  db.session.add(PromoCode(code="BANYA",discount_percent=30,active=True))
  db.session.commit()
 dubai_promo=PromoCode.query.filter_by(code="DUBAI").first()
 if dubai_promo:
  dubai_promo.active=False
 kotik_promo=PromoCode.query.filter_by(code="KOTIK").first()
 if not kotik_promo:
  db.session.add(PromoCode(code="KOTIK",discount_percent=20,active=True))
 else:
  kotik_promo.discount_percent=20
  kotik_promo.active=True
 db.session.commit()
def telegram_startup_setup():
 import time
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 secret=os.getenv("TELEGRAM_WEBHOOK_SECRET","").strip()
 if not token or not secret:
  app.logger.warning("Telegram setup skipped: missing configuration")
  return
 base=os.getenv("TELEGRAM_WEBHOOK_BASE_URL","https://flankvpn.ru").strip().rstrip("/")
 if not base.startswith("https://"):
  app.logger.warning("Telegram setup skipped: HTTPS required")
  return
 api="https://api.telegram.org/bot"+token+"/"
 tasks=[
  ("setWebhook",{"url":base+"/telegram/webhook/"+secret,"drop_pending_updates":False,"allowed_updates":["message","edited_message","callback_query","chat_join_request"],"max_connections":4}),
  ("setMyDescription",{"description":"🐱 Добро пожаловать в FlankVPN!\n\n1 день бесплатно, безлимитный трафик и до 3 устройств. Подключение через 4net Proxy / OneXray (iPhone) или v2RayTun (Android / Windows). Нажми Start, чтобы начать."}),
  ("setMyShortDescription",{"short_description":"FlankVPN — 1 день бесплатно. Безлимитный трафик, до 3 устройств."})
 ]
 for attempt in range(5):
  remaining=[]
  for method,payload in tasks:
   try:
    resp=requests.post(api+method,json=payload,timeout=(4,10))
    if not resp.ok or not resp.json().get("ok"):
     app.logger.warning("Telegram setup %s failed: HTTP %s",method,resp.status_code)
     remaining.append((method,payload))
    else: app.logger.warning("Telegram setup %s successful",method)
   except Exception as exc:
    app.logger.warning("Telegram setup %s failed: %s",method,type(exc).__name__)
    remaining.append((method,payload))
  tasks=remaining
  if not tasks: return
  if attempt<4: time.sleep(10*(attempt+1))

def telegram_watchdog():
 import time
 telegram_startup_setup()
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 secret=os.getenv("TELEGRAM_WEBHOOK_SECRET","").strip()
 if not token or not secret: return
 base=os.getenv("TELEGRAM_WEBHOOK_BASE_URL","https://flankvpn.ru").strip().rstrip("/")
 if not base.startswith("https://"): return
 expected=base+"/telegram/webhook/"+secret
 api="https://api.telegram.org/bot"+token+"/"
 while True:
  time.sleep(60)
  try:
   response=requests.get(api+"getWebhookInfo",timeout=(3,8))
   data=response.json()
   if not response.ok or not data.get("ok"):
    app.logger.warning("Telegram watchdog API unavailable: HTTP %s",response.status_code)
    continue
   info=data.get("result") or {}
   pending=info.get("pending_update_count",0)
   app.logger.info("Telegram watchdog pending=%s last_error_date=%s",pending,info.get("last_error_date"))
   if info.get("url")!=expected or "chat_join_request" not in (info.get("allowed_updates") or []):
    result=requests.post(api+"setWebhook",json={"url":expected,"drop_pending_updates":False,"allowed_updates":["message","edited_message","callback_query","chat_join_request"],"max_connections":4},timeout=(3,8))
    app.logger.warning("Telegram watchdog restored webhook: %s",bool(result.ok and result.json().get("ok")))
   elif pending:
    app.logger.warning("Telegram watchdog queue pending=%s last_error_date=%s",pending,info.get("last_error_date"))
  except Exception as exc:
   app.logger.warning("Telegram watchdog failed: %s",type(exc).__name__)

def telegram_polling_worker():
 import time
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 if not token: return
 api="https://api.telegram.org/bot"+token+"/"
 offset=None
 ready=False
 while True:
  try:
   if not ready:
    response=requests.post(api+"deleteWebhook",json={"drop_pending_updates":False},timeout=(4,10))
    if not response.ok or not response.json().get("ok"):
     time.sleep(5); continue
    ready=True
    for method,payload in (
     ("setMyDescription",{"description":"🐱 FlankVPN — первый день бесплатно, без карты. Выбери устройство и подключись по инструкции."}),
     ("setMyShortDescription",{"short_description":"FlankVPN — 1 день бесплатно. Подключение без банковской карты."})
    ):
     try: requests.post(api+method,json=payload,timeout=(3,5)).raise_for_status()
     except Exception: app.logger.warning("Telegram description update failed: %s",method)
    app.logger.warning("Telegram long polling started")
   payload={"timeout":20,"allowed_updates":["message","edited_message","callback_query","chat_join_request"]}
   if offset is not None: payload["offset"]=offset
   response=requests.post(api+"getUpdates",json=payload,timeout=(5,30))
   if response.status_code==409:
    ready=False
    time.sleep(10); continue
   response.raise_for_status()
   data=response.json()
   if not data.get("ok"): time.sleep(3); continue
   for update in data.get("result",[]):
    try:
     with app.app_context():
      process_telegram_update(update,token)
    except Exception as exc:
     app.logger.warning("Telegram update failed: %s",type(exc).__name__)
    offset=int(update["update_id"])+1
  except Exception as exc:
   app.logger.warning("Telegram polling retry: %s",type(exc).__name__)
   time.sleep(3)

if os.getenv("TELEGRAM_AUTO_SETUP","1")=="1":
 from threading import Thread
 Thread(target=telegram_polling_worker if os.getenv("TELEGRAM_MODE","polling")=="polling" else telegram_watchdog,daemon=True,name="telegram-worker").start()

def telegram_subscription_notice_worker():
 import time
 app.logger.warning("Subscription reminder worker started (email + Telegram, no external scheduler required)")
 next_recovery=0
 recovery_offset=0
 while True:
  try:
   with app.app_context():
    now=datetime.utcnow()
    users=User.query.filter(User.subscription_expires_at>now-timedelta(days=1),User.subscription_expires_at<=now+timedelta(days=7)).all()
    emails=0; telegrams=0; failures=0
    for user in users:
     try:
      e,t,f=subscription_notice_for_user(user)
      emails+=e; telegrams+=t; failures+=f
     except Exception as exc:
      db.session.rollback()
      failures+=1
      app.logger.warning("Subscription reminder user=%s error=%s",user.id,type(exc).__name__)
    if emails or telegrams or failures:
     app.logger.warning("Subscription reminders checked=%s email_sent=%s telegram_sent=%s failed=%s",len(users),emails,telegrams,failures)
    # Recover missing expiry dates locally, even if the GitHub scheduler is unavailable.
    if time.monotonic()>=next_recovery:
     next_recovery=time.monotonic()+300
     base=os.getenv("H1_API_BASE","").rstrip("/")
     token=os.getenv("H1_API_TOKEN","").strip()
     if base and token:
      missing=User.query.filter(User.h1_client_name.isnot(None),User.subscription_expires_at.is_(None),User.id>recovery_offset).order_by(User.id).limit(5).all()
      if not missing: recovery_offset=0
      for user in missing:
       recovery_offset=user.id
       try:
        response=requests.get(base+"/info",headers={"Authorization":"Bearer "+token},params={"name":user.h1_client_name},timeout=(3,5))
        response.raise_for_status()
        data=response.json()
        expiry=extract_subscription_expiry(data.get("client",data))
        if expiry:
         db.session.refresh(user)
         if user.subscription_expires_at is None:
          user.subscription_expires_at=expiry
          db.session.commit()
          subscription_notice_for_user(user)
       except Exception as exc:
        db.session.rollback()
        app.logger.warning("Subscription expiry recovery user=%s error=%s",user.id,type(exc).__name__)
  except Exception as exc:
   app.logger.warning("Subscription reminder worker failed: %s",type(exc).__name__)
  time.sleep(60)

from threading import Thread
Thread(target=telegram_subscription_notice_worker,daemon=True,name="telegram-subscription-reminders").start()

def registration_reminder_worker():
 import time
 while True:
  time.sleep(60)
  try:
   with app.app_context():
    now=datetime.utcnow()
    key=os.getenv("RESEND_API_KEY","").strip()
    sender=os.getenv("RESEND_FROM_EMAIL","").strip()
    if not key or not sender: continue
    rows=RegistrationReminder.query.filter(RegistrationReminder.sent_at.is_(None),RegistrationReminder.due_at<=now).limit(20).all()
    for row in rows:
     email=row.email
     user=User.query.filter(func.lower(User.email)==email).first()
     if user and (user.subscription_expires_at or Order.query.filter_by(user_id=user.id).first()):
      row.sent_at=now; db.session.commit(); continue
     if row.due_at<now-timedelta(hours=24):
      row.sent_at=now; db.session.commit(); continue
     # Claim before sending to avoid duplicate reminders across restarts.
     changed=RegistrationReminder.query.filter_by(email=email,sent_at=None).update({"sent_at":now})
     db.session.commit()
     if not changed: continue
     url="https://flankvpn.ru/dashboard" if user else "https://flankvpn.ru/register"
     try:
      response=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"},json={"from":sender,"to":[email],"subject":"FlankVPN — продолжи подключение","text":"Ты начал регистрацию во FlankVPN. Продолжить: "+url+". Если это был не ты, проигнорируй письмо. Повторных напоминаний не будет.","html":"<h2>Остался всего один шаг!</h2><p>Продолжи подключение FlankVPN.</p><p><a href='"+url+"'>Продолжить</a></p><p>Если это был не ты, проигнорируй письмо. Повторных напоминаний не будет.</p>"},timeout=(3,10))
      if not response.ok: app.logger.warning("Registration reminder rejected: HTTP %s",response.status_code)
     except Exception as exc:
      app.logger.warning("Registration reminder failed: %s",type(exc).__name__)
  except Exception as exc:
   app.logger.warning("Registration reminder worker failed: %s",type(exc).__name__)

from threading import Thread
Thread(target=registration_reminder_worker,daemon=True,name="registration-reminders").start()

def lifecycle_mail_worker():
 import time
 while True:
  time.sleep(120)
  try:
   with app.app_context():
    now=datetime.utcnow()
    key=os.getenv("RESEND_API_KEY","").strip()
    sender=os.getenv("RESEND_FROM_EMAIL","").strip()
    if not key or not sender: continue
    rows=LifecycleMail.query.filter(LifecycleMail.expired_sent.is_(False)).all()
    for row in rows:
     try:
      user=db.session.get(User,row.user_id)
      if not user or not user.email or user.email.endswith("@telegram.flankvpn.local"): continue
      linked=TelegramAccount.query.filter_by(user_id=user.id).first()
      conditions=[Order.user_id==user.id,func.lower(Order.email)==user.email.lower()]
      if linked: conditions.append(Order.telegram_id==linked.telegram_id)
      orders=Order.query.filter(or_(*conditions)).all()
      if any(o.tariff_key!="trial" and o.status=="active" for o in orders):
       row.first_sent=True; row.second_sent=True; row.expired_sent=True; db.session.commit(); continue
      if any(o.status in ("processing","awaiting_payment") for o in orders): continue
      trial=any(o.tariff_key=="trial" for o in orders)
      claimed=db.session.get(TrialClaim,"email:"+user.email.lower()) or db.session.get(TrialClaim,"user:"+str(user.id))
      if linked: claimed=claimed or db.session.get(TrialClaim,"telegram:"+str(linked.telegram_id))
      expiry=user.subscription_expires_at
      if linked:
       shadow=User.query.filter_by(email="telegram_"+str(linked.telegram_id)+"@telegram.flankvpn.local").first()
       if shadow and shadow.subscription_expires_at and (not expiry or shadow.subscription_expires_at>expiry): expiry=shadow.subscription_expires_at
      stage=None
      if trial and expiry and expiry<=now-timedelta(days=1):
       stage="expired_sent"; subject="🐱 Котик ждёт твоего возвращения"; body="Пробный период закончился. Продли подписку FlankVPN."; url="https://flankvpn.ru/tariffs"; button="Выбрать тариф"
       promo=PromoCode.query.filter_by(code="KOTIK",active=True).first()
       if promo and (not promo.expires_at or promo.expires_at>=now) and not PromoCodeRedemption.query.filter_by(user_id=user.id,promo_code_id=promo.id).first() and (promo.usage_limit is None or PromoCodeRedemption.query.filter_by(promo_code_id=promo.id).count()<promo.usage_limit):
        body+=f" Скидка {promo.discount_percent}% по промокоду KOTIK."
      elif not trial and not claimed and not expiry and not orders:
       age=now-row.enrolled_at
       if age>=timedelta(days=1) and not row.second_sent:
        stage="second_sent"; subject="Твой бесплатный день ждёт тебя"; body="Попробуй FlankVPN: 1 день бесплатно."; url="https://flankvpn.ru/trial"; button="Получить 1 день бесплатно"
       elif age>=timedelta(minutes=5) and not row.first_sent:
        stage="first_sent"; subject="Остался всего один шаг"; body="Ты создал аккаунт, но ещё не активировал VPN. Получи 1 день бесплатно."; url="https://flankvpn.ru/trial"; button="Активировать VPN"
      if not stage: continue
      response=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+key,"Idempotency-Key":f"flankvpn-lifecycle-{user.id}-{stage}"},json={"from":sender,"to":[user.email],"subject":subject,"text":body+" "+url,"html":f"<h2>{subject}</h2><p>{body}</p><p><a href='{url}' style='background:#5950e5;color:white;padding:12px 20px;border-radius:8px;text-decoration:none'>{button}</a></p>"},timeout=(3,10))
      response.raise_for_status()
      setattr(row,stage,True)
      if stage=="second_sent": row.first_sent=True
      db.session.commit()
     except Exception as exc:
      db.session.rollback()
      app.logger.warning("Lifecycle email failed: %s",type(exc).__name__)
  except Exception as exc:
   app.logger.warning("Lifecycle worker failed: %s",type(exc).__name__)

from threading import Thread
Thread(target=lifecycle_mail_worker,daemon=True,name="lifecycle-mail").start()

def telegram_payment_reconcile_worker():
 import time
 while True:
  time.sleep(60)
  try:
   with app.app_context():
    if not os.getenv("YOOKASSA_SHOP_ID") or not os.getenv("YOOKASSA_SECRET_KEY"): continue
    rows=Order.query.filter(Order.telegram_id.isnot(None),Order.yookassa_payment_id.isnot(None),Order.status.in_(("awaiting_payment","awaiting_review")),Order.created_at>=datetime.utcnow()-timedelta(days=7)).order_by(Order.id.desc()).limit(100).all()
    ids=[row.yookassa_payment_id for row in rows]
    for payment_id in ids:
     try:
      process_yookassa_payment(payment_id,pending_only=True)
     except Exception:
      db.session.rollback()
      app.logger.exception("Telegram payment reconciliation failed")
  except Exception:
   app.logger.exception("Telegram payment reconciliation worker failed")

Thread(target=telegram_payment_reconcile_worker,daemon=True,name="telegram-payment-reconcile").start()

def client_migration_notice_worker():
 import time
 from sqlalchemy.exc import IntegrityError
 time.sleep(10)
 message=("🐱 Важное обновление FlankVPN!\n\nHapp и INCY недоступны для новой загрузки в российском App Store. Если приложение уже установлено и работает, удалять его не нужно. Если возникли проблемы, посмотри актуальные варианты для iPhone на странице подключения или попробуй v2RayTun на Android и компьютере.\n\nСкопируй свою действующую ссылку подписки и импортируй её в новое приложение. Повторно оплачивать подписку не нужно.\n\nСкачать приложения: https://flankvpn.ru/connection\nПоддержка: https://flankvpn.ru/support")
 deadline=datetime(2026,12,16)
 while datetime.utcnow()<deadline:
  try:
   with app.app_context():
    users=User.query.filter(User.subscription_expires_at>datetime.utcnow()).all()
    emails={u.email.strip().lower() for u in users if u.email and not u.email.endswith("@telegram.flankvpn.local")}
    ids={u.id for u in users}
    chats={str(a.telegram_id) for a in TelegramAccount.query.all()}
    chats.update(str(v.telegram_id) for v in BotVisitor.query.all())
    chats.update(u.email[len("telegram_"):].split("@",1)[0] for u in users if u.email.startswith("telegram_") and u.email.endswith("@telegram.flankvpn.local"))
    if ids:
     chats.update(str(o.telegram_id) for o in Order.query.filter(Order.user_id.in_(ids),Order.telegram_id.isnot(None)).all())
    key=os.getenv("RESEND_API_KEY","").strip()
    sender=os.getenv("RESEND_FROM_EMAIL","").strip()
    token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
    recipients=([("email",e) for e in sorted(emails)] if key and sender else [])+([("telegram",t) for t in sorted(chats) if t.isdigit()] if token else [])
    for channel,recipient in recipients:
     rid=channel+":"+recipient
     existing=db.session.get(ClientMigrationNotice,rid)
     if existing and existing.status!="failed": continue
     try:
      if existing:
       claimed=ClientMigrationNotice.query.filter_by(recipient_key=rid,status="failed").update({"status":"claimed"})
       db.session.commit()
       if not claimed: continue
      else:
       db.session.add(ClientMigrationNotice(recipient_key=rid,status="claimed"))
       db.session.commit()
     except IntegrityError:
      db.session.rollback(); continue
     try:
      if channel=="email":
       import hashlib
       response=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+key,"Idempotency-Key":"flankvpn-client-migration-20261209-"+hashlib.sha256(recipient.encode()).hexdigest()},json={"from":sender,"to":[recipient],"subject":"FlankVPN — важное обновление приложений","text":message},timeout=15)
      else:
       response=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",json={"chat_id":recipient,"text":message,"disable_web_page_preview":True,"reply_markup":{"inline_keyboard":[[{"text":"Скачать и инструкция","url":"https://flankvpn.ru/connection"}],[{"text":"Личный кабинет","url":"https://flankvpn.ru/dashboard"}]]}},timeout=15)
      if channel=="telegram" and response.status_code in (400,403):
       row=db.session.get(ClientMigrationNotice,rid)
       row.status="unreachable"; db.session.commit(); continue
      response.raise_for_status()
      if channel=="telegram" and not response.json().get("ok"): raise RuntimeError("Telegram did not confirm delivery")
      row=db.session.get(ClientMigrationNotice,rid)
      row.status="sent"
      db.session.commit()
     except Exception as exc:
      db.session.rollback()
      row=db.session.get(ClientMigrationNotice,rid)
      if row: row.status="failed"; db.session.commit()
      app.logger.warning("Client migration notice failed: %s",type(exc).__name__)
     time.sleep(0.6)
  except Exception as exc:
   app.logger.warning("Client migration worker failed: %s",type(exc).__name__)
  time.sleep(300)

Thread(target=client_migration_notice_worker,daemon=True,name="client-migration-notice").start()

def stars_send_notice(channel,recipient,day=None):
 import hashlib
 from sqlalchemy.exc import IntegrityError
 if db.session.get(StarsContest,1): return
 day=day or datetime.utcnow().strftime("%Y%m%d")
 rid="daily:"+day+":"+channel+":"+recipient
 if db.session.get(StarsNotice,rid): return
 key=os.getenv("RESEND_API_KEY","").strip()
 sender=os.getenv("RESEND_FROM_EMAIL","").strip()
 token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
 if channel=="email" and not (key and sender): return
 if channel=="telegram" and not token: return
 try:
  db.session.add(StarsNotice(recipient_key=rid)); db.session.commit()
 except IntegrityError:
  db.session.rollback(); return
 message="⭐ Розыгрыш 800 Telegram Stars от FlankVPN!\n\nУчастие добровольное и не требуется для использования VPN или бота. Условия и участие — в разделе розыгрыша. 🐱❤️\n\nУчаствовать: https://flankvpn.ru/giveaway"
 try:
  if channel=="email":
   resp=requests.post("https://api.resend.com/emails",headers={"Authorization":"Bearer "+key,"Idempotency-Key":"flankvpn-stars-"+hashlib.sha256(rid.encode()).hexdigest()},json={"from":sender,"to":[recipient],"subject":"Розыгрыш 800 звёзд FlankVPN","text":message},timeout=15)
  else:
   resp=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",json={"chat_id":recipient,"text":message,"reply_markup":{"inline_keyboard":[[{"text":"⭐ Участвовать","callback_data":"stars_giveaway"}],[{"text":"Оформить подписку","callback_data":"show_tariffs"}]]}},timeout=15)
  if resp.status_code not in (400,403): resp.raise_for_status()
 except Exception as exc:
  app.logger.warning("Stars notice delivery uncertain: %s",type(exc).__name__)

def stars_notice_after_payment(order):
 try:
  uid=order.user_id
  if StarsEntry.query.filter_by(user_id=uid).first(): return
  email=(order.email or "").strip().lower()
  linked=TelegramAccount.query.filter_by(user_id=uid).first()
  tid=str(order.telegram_id or (linked.telegram_id if linked else ""))
  if email and not email.endswith("@telegram.flankvpn.local"):
   stars_send_notice("email",email,"order"+str(order.id))
  if tid.isdigit():
   stars_send_notice("telegram",tid,"order"+str(order.id))
 except Exception as exc:
  db.session.rollback()
  app.logger.warning("Stars payment notice failed: %s",type(exc).__name__)

def stars_notice_worker():
 import time
 time.sleep(20)
 while True:
  try:
   with app.app_context():
    if db.session.get(StarsContest,1): return
    entries=StarsEntry.query.all()
    joined_users={e.user_id for e in entries}
    joined_chats={e.telegram_id for e in entries}
    users=User.query.all()
    emails={u.email.strip().lower() for u in users if u.id not in joined_users and u.email and not u.email.endswith("@telegram.flankvpn.local")}
    chats={str(a.telegram_id) for a in TelegramAccount.query.all() if a.user_id not in joined_users} | {str(v.telegram_id) for v in BotVisitor.query.all()}
    chats.update(str(o.telegram_id) for o in Order.query.filter(Order.telegram_id.isnot(None)).all() if o.user_id not in joined_users)
    for channel,recipient in [("email",e) for e in sorted(emails)]+[("telegram",t) for t in sorted(chats-joined_chats) if t.isdigit()]:
     if db.session.get(StarsContest,1): return
     stars_send_notice(channel,recipient)
     time.sleep(0.6)
  except Exception as exc:
   app.logger.warning("Stars notice worker failed: %s",type(exc).__name__)
  time.sleep(300)

Thread(target=stars_notice_worker,daemon=True,name="stars-notice").start()

def telegram_contact_sync_worker():
 import time
 time.sleep(8)
 while True:
  try:
   token=os.getenv("TELEGRAM_BOT_TOKEN","").strip()
   if token:
    with app.app_context():
     known={row.telegram_id:row.username for row in TelegramContact.query.all()}
     ids=set(known)
     ids.update(row.telegram_id for row in BotVisitor.query.all())
     ids.update(row.telegram_id for row in TelegramAccount.query.all())
     ids.update(row[0] for row in db.session.query(Order.telegram_id).filter(Order.telegram_id.isnot(None)).distinct().all())
    ids=sorted((tid for tid in ids if tid and tid.isascii() and tid.isdigit()),key=lambda tid:(bool(known.get(tid)),tid))
    with requests.Session() as http:
     for tid in ids:
      try:
       response=http.post("https://api.telegram.org/bot"+token+"/getChat",json={"chat_id":int(tid)},timeout=(4,8))
       if response.status_code==429:
        delay=response.json().get("parameters",{}).get("retry_after",30)
        time.sleep(max(1,min(int(delay),300)))
        continue
       if response.status_code==401: break
       if not response.ok: continue
       data=response.json()
       chat=data.get("result") or {}
       if not data.get("ok") or chat.get("type")!="private" or str(chat.get("id"))!=tid: continue
       username=str(chat.get("username") or "")
       username=username if username.isascii() and username.replace("_","").isalnum() and len(username)<=64 else None
       with app.app_context():
        row=db.session.get(TelegramContact,tid)
        if row is None:
         db.session.add(TelegramContact(telegram_id=tid,username=username))
        elif row.username==known.get(tid):
         row.username=username
        db.session.commit()
      except Exception as exc:
       app.logger.warning("Telegram contact sync failed: %s",type(exc).__name__)
      finally:
       time.sleep(0.35)
  except Exception as exc:
   app.logger.warning("Telegram contact sync cycle failed: %s",type(exc).__name__)
  time.sleep(21600)

Thread(target=telegram_contact_sync_worker,daemon=True,name="telegram-contact-sync").start()

if __name__=="__main__": app.run(host="0.0.0.0",port=5000,debug=False)
