# وفا (Vafa) — کوپایلوت هوشمند رشد و حفظ مشتری برای خرده‌فروشی

به‌جای تخفیف کور برای همه، برای هر مشتری بهترین اقدام بعدی را پیدا می‌کنیم: چه کسی، چه زمانی، از چه کانالی، با چه پیشنهادی.

## محتوای این رپو

| بخش | توضیح | مسیر |
|---|---|---|
| پیچ‌دک | ارائه‌ی ۱۰ اسلایدی فارسی برای سرمایه‌گذار/تیم | [`outputs/vafa-pitch-deck.pdf`](outputs/vafa-pitch-deck.pdf) |
| معماری فنی | نقشه‌ی کامل سیستم از منبع داده تا ارسال پیام | [`docs/architecture.md`](docs/architecture.md) |
| MVP — موتور تصمیم | موتور rule-based و قابل‌توضیح next-best-action + داده‌ی نمونه + API | [`mvp/`](mvp/) |
| لندینگ‌پیج | صفحه‌ی معرفی محصول برای اعتبارسنجی بازار | [`landing/index.html`](landing/index.html) |

## اجرای سریع MVP

```bash
# از ریشه‌ی مخزن؛ اجرای دمو با تاریخ ثابت داده‌های نمونه
python3 mvp/engine/next_best_action.py --as-of 2026-07-24

# نصب وابستگی‌های API و تست
python3 -m venv .venv
.venv/bin/pip install -r mvp/requirements-dev.txt
.venv/bin/python -m unittest discover -s mvp -p 'test_*.py' -v

# اجرای API در محیط توسعه‌ی خودتان
# اگر Docker روی 8000 در حال اجراست، از پورت دیگری استفاده کنید
.venv/bin/uvicorn mvp.api.main:app --port 8001
```

اگر خطای `address already in use` گرفتید، یعنی پورت اشغال است. یا کانتینر را ببندید
(`docker compose down`) یا پورت دیگری بدهید (`--port 8001`). برای دیدن اینکه چه چیزی
پورت را گرفته: `lsof -nP -iTCP:8000 -sTCP:LISTEN`.

Docker و اجرای محلی دیتابیس جداگانه دارند (کانتینر روی volume خودش، اجرای محلی روی
`var/vafa.db`)، بنابراین داده‌شان با هم قاطی نمی‌شود؛ تنها تضاد واقعی همان پورت است.

## Docker (synthetic demo only)

On your Docker host, run from the repository root:

```bash
docker compose up --build -d
docker compose ps
docker compose logs --tail=100 vafa
docker compose down
```

The dashboard is at `/dashboard`, API docs at `/docs`, and the health check uses
`GET /`. Compose binds port 8000 to the host loopback interface only. For remote
access, use an authenticated reverse proxy; do not expose this unauthenticated
synthetic demo or load real customer data.

The image runs as a non-root user with one Uvicorn worker. State is stored in SQLite
at `/app/var/vafa.db` on the `vafa-data` volume, so campaigns, points, coupons,
referrals, feedback, tokens, journeys, segments, experiments and delivery records
survive container restarts and rebuilds. SQLite allows one writer, so keep a single
worker; multiple replicas would each need their own database. No message delivery
service is included: "delivered" means recorded in the ledger. Compose uses a
read-only root filesystem with the database volume as the only writable path.
`VAFA_CORS_ORIGINS` optionally allows specific frontend origins; it is not authentication.

Only runtime Python files, synthetic CSV fixtures, and the dashboard are copied
into the image; local dependencies, Git metadata, project configuration and secrets
are excluded by the build-context allowlist. Docker image build/run must be verified
on a Docker host; application tests alone do not validate the image.

Docker Compose uses host networking only while building so pip can use the host DNS resolver; the application container remains loopback-bound and isolated at runtime. If the Docker installation rejects `build.network`, use `docker compose build --network=host` or configure Docker Desktop DNS.

## API و داده‌ی آزمایشی

این پروژه یک دموی **فقط‌خواندنی** است، نه سرویس آماده‌ی تولید؛ همه‌ی ۱۷ مشتری و مکالمه‌ها ساختگی‌اند و هیچ پیامی ارسال نمی‌شود. تاریخ مرجع داده‌ها `2026-07-24` است. بدون `as_of` موتور از تاریخ روز استفاده می‌کند؛ برای بازتولید دمو از تاریخ مرجع استفاده کنید. تغییر تاریخ فقط زمان ارزیابی سیگنال‌ها را عوض می‌کند، نه snapshot فیلدهای تجمیعی مشتری؛ این قابلیت بک‌تست تاریخی نیست.

| مسیر GET | نتیجه |
|---|---|
| `/` | در مرورگر به `/dashboard` هدایت می‌شود؛ برای ابزارها و health check همان JSON وضعیت سرویس برمی‌گردد |
| `/demo` | تاریخ snapshot، تعداد مشتریان و توزیع ۹ نوع اقدام |
| `/analytics?as_of=2026-07-24` | خلاصه‌ی داشبورد: تعداد کل، قابل اقدام، فوریت، کانال، شهر و نوع اقدام |
| `/analytics?urgency=high&city=تهران` | همان خلاصه با فیلتر فوریت و شهر |
| `/next-best-action?as_of=2026-07-24&action_type=care&channel=whatsapp` | فهرست پیشنهادها با فیلتر نوع اقدام، فوریت، کانال یا شهر |
| `/dashboard` | همان لندینگ/داشبورد؛ وقتی API این فایل را سرو کند، داده از `/next-best-action` خوانده می‌شود |
| `/openapi.json` | قرارداد پاسخ‌ها و پارامترها |
| `/docs` و `/redoc` | مستندات تولیدشده‌ی API |

تاریخ نامعتبر پاسخ ۴۲۲ دارد. نمونه‌ی خروجی آماده: [`mvp/demo-actions.json`](mvp/demo-actions.json). تست‌ها با HTTP درون‌پردازه‌ای اجرا می‌شوند؛ نیازی به مرورگر یا سرور دائمی ندارند.

قواعد ایمنی: عدم مزاحمت و نبود رضایت، همه‌ی پیام‌ها را متوقف می‌کند. چهار پیام در ۳۰ روز همه‌ی پیشنهادهای فروش را متوقف می‌کند، اما رسیدگی به شکایت با رضایت همچنان اولویت دارد. رویداد آینده نادیده گرفته می‌شود؛ تکمیل جدیدتر سبد، رهاشدگی قبلی را بی‌اثر می‌کند. چون شناسه‌ی سبد موجود نیست، فعلاً برای هر مشتری یک جریان سبد فرض می‌شود.

سناریوهای `C013` تا `C017` به‌ترتیب نبود رضایت، شکایت با خستگی پیام، ارسال رایگان با کانال جایگزین، یادآوری سبد و خرید تکمیل‌شده را پوشش می‌دهند. `C003` محدودیت پیام و `C010` عدم مزاحمت را بررسی می‌کنند.

داشبورد تعاملی نمونه در `landing/index.html` خلاصه‌ی پیشنهادها، فیلتر فوریت/رسیدگی/کانال و جزئیات دلیل هر مشتری را نمایش می‌دهد. اگر صفحه از همان دامنه‌ی API (مسیر `/dashboard`) باز شود، پیشنهادها از `/next-best-action` خوانده می‌شوند؛ در غیر این صورت، مثل GitHub Pages، نسخه‌ی نمونه‌ی محلی نمایش داده می‌شود. منبع فعال داده در بالای داشبورد نوشته می‌شود.

وقتی صفحه از API سرو شود، دکمه‌های کمپین واقعاً صف بررسی را صدا می‌زنند: «زمان‌بندی» کمپین را `pending` می‌سازد، «تأیید» آن را `approved` و «رد» آن را با دلیل `rejected` می‌کند؛ متن ویرایش‌شده پیش از بررسی ذخیره می‌شود و مشتری بدون رضایت یا با عدم مزاحمت پیام خطا می‌گیرد. در حالت استاتیک همین دکمه‌ها فقط پیام نمایشی نشان می‌دهند.

تاریخ ارزیابی با پارامتر `?as_of=YYYY-MM-DD` روی آدرس داشبورد تعیین می‌شود و به همه‌ی درخواست‌ها (پیشنهادها، بخش RFM، پرونده‌ی مشتری و مسیر خودکار) یکسان داده می‌شود؛ بدون پارامتر، تاریخ امروز استفاده می‌شود. برای بازتولید سناریوهای داده‌ی نمونه، `/dashboard?as_of=2026-07-24` را باز کنید.

برای سرو کردن صفحه و API از یک منبع، مثل محیط توسعه‌ی محلی، متغیر `VAFA_CORS_ORIGINS` لازم نیست؛ فقط API را اجرا کنید و `/dashboard` را باز کنید. اگر رابط را روی دامنه‌ی دیگری میزبانی می‌کنید، همان دامنه را در `VAFA_CORS_ORIGINS` (با کاما جدا کنید) بدهید. این پروژه هیچ احراز هویتی ندارد؛ بنابراین فقط از داده‌ی ساختگی استفاده کنید.

## مدیریت کمپین (حافظه‌ی موقت)

این بخش فقط صف بررسی است؛ هیچ پیامی ارسال نمی‌شود و داده‌ها با ری‌استارت سرویس پاک می‌شوند.

| مسیر | کاری که انجام می‌دهد |
|---|---|
| `POST /campaigns/preview?customer_id=C001&as_of=2026-07-24` | پیش‌نمایش پیام و کانال؛ برای مشتری بدون رضایت یا با عدم مزاحمت: ۴۲۲ |
| `POST /campaigns?customer_ids=C001&customer_ids=C002&as_of=2026-07-24` | ساخت کمپین pending؛ مشتری ناموجود ۴۰۴، عدم رضایت ۴۲۲، کمپین تکراری ۴۰۹ |
| `PATCH /campaigns/{id}` با `{"message_fa": "..."}` | ویرایش متن فقط در وضعیت pending |
| `POST /campaigns/{id}/approve` یا `/cancel` | تغییر وضعیت؛ بررسی دوباره ۴۰۹ |
| `POST /campaigns/{id}/reject` با `{"reason": "..."}` | رد با دلیل اجباری |
| `GET /campaigns?status=pending` و `GET /campaigns/summary` | فهرست و خلاصه‌ی وضعیت‌ها |

متن اصلی پیشنهاد در `original_message_fa` نگه داشته می‌شود تا تصمیم‌های ویرایش‌شده قابل ردیابی باشند.

## میز مشتریان، باشگاه، مسیر خودکار، بخش پویا، پیش‌بینی، آزمایش A/B و اتصال‌ها

سه ماژول دیگر روی همان داده‌ی ساختگی کار می‌کنند؛ وضعیتشان در حافظه است و با ری‌استارت پاک می‌شود. اعداد اعتبار و کوپن فقط محاسباتی است و روی سفارش واقعی اعمال نمی‌شود.

| مسیر | کاری که انجام می‌دهد |
|---|---|
| `GET /customers?q=سارا&tag=vip` | جست‌وجوی فارسی در میز مشتریان و فیلتر برچسب |
| `GET /customers/{id}` | پرونده ۳۶۰ درجه: پروفایل، رضایت کانال، سبد، مکالمه، پیشنهاد، امتیاز، معرفی و بازخورد |
| `PUT /customers/{id}/tags` | ذخیره‌ی حداکثر ۱۰ برچسب نرمال‌شده برای سگمنت‌سازی دستی |
| `POST /customers/{id}/referrals` | ثبت معرفی مشتری؛ بدون سفارش تأییدشده پاداش صادر نمی‌شود و زنجیره حلقه نمی‌خورد |
| `PUT /customers/{id}/feedback` و `GET /customers/feedback/summary` | ثبت امتیاز ۰ تا ۱۰ و محاسبه‌ی NPS با مخرج پاسخ‌های واقعی |
| `GET /loyalty/segments?as_of=2026-07-24` | بخش‌بندی RFM هر مشتری (وفادار ارزشمند، وفادار، تازه‌وارد، در خطر ریزش، غیرفعال) و شمارش هر بخش |
| `GET /loyalty/customers/C006` | پروفایل مشتری با امتیاز RFM، بخش و نسبت ریسک ریزش |
| `GET /loyalty/points?customer_id=C001` | موجودی امتیاز از خریدها و پاداش باشگاه |
| `POST /loyalty/points?customer_id=C001` با `{"points": 100, "reason": "..."}` | ثبت امتیاز دستی؛ امتیاز منفی بیشتر از موجودی ۴۲۲ |
| `POST /loyalty/customers/C001/credit` با `{"points": 50}` | تبدیل امتیاز به اعتبار کیف پول (هر امتیاز ۱۰۰۰ تومان، انقضا ۹۰ روز) |
| `POST /loyalty/coupons` با `{"customer_id": "C002", "discount_toman": 100000}` | صدور کوپن اختصاصی؛ سقف تخفیف ۵۰۰٬۰۰۰ تومان |
| `POST /loyalty/coupons/{code}/validate` با `{"order_value_toman": 700000}` | اعتبارسنجی کد، محاسبه‌ی مبلغ نهایی؛ منقضی/باطل‌شده ۴۲۲ |
| `POST /automation` | ساخت مسیر خودکار با تریگر `cart_abandoned`، `complaint` یا `churn_risk` و حداکثر ۶ مرحله |
| `POST /automation/{id}/schedule` با `{"customer_id": "C001"}` | برنامه‌ی زمانی هر مرحله؛ ساعت مجاز ۹ تا ۲۱ و سقف ۲ پیام در هفته |
| `POST /automation/{id}/pause` و `/resume` | توقف و فعال‌سازی مسیر |
| `POST /integrations/tokens` با `{"name": "...", "scopes": ["recommendations:read"]}` | توکن دسترسی محدود؛ مسیر `/integrations/protected/recommendations` بدون توکن ۴۰۱ و بدون دسترسی ۴۰۳ |
| `POST /integrations/webhooks` با `{"url": "https://...", "events": ["campaign.approved"]}` | ثبت وبهوک و دریافت secret امضا |
| `POST /integrations/webhooks/{id}/deliveries` | محاسبه‌ی امضای HMAC-SHA256 و برنامه‌ی تلاش مجدد (`?simulate_failure=true`) |
| `GET|POST /integrations/branches` | فهرست شهرها با تعداد مشتری و علامت‌گذاری شعبه |
| `POST /segments/preview` با `{"name": "...", "rules": [...]}` | شمارش زنده‌ی یک بخش پویا؛ فیلدهای مجاز: بخش RFM، سطح، شهر، نسبت/احتمال ریزش، تعداد/مبلغ خرید، روز از آخرین خرید، رضایت بازاریابی و برچسب |
| `POST /segments` و `GET /segments[/{id}]` | ذخیره، فهرست و حذف بخش‌های پویا (حداکثر ۵۰، نام یکتا) |
| `GET /predictions` و `/predictions/summary` | احتمال ریزش قاعده‌محور، باند ریسک، تاریخ تخمینی خرید بعدی و مشتری‌های عقب‌افتاده |
| `GET /portal/{customer_id}` | نمای مشتری‌محور: سطح، امتیاز، فاصله تا پاداش بعدی، اعتبار کیف پول و کوپن‌های فعال |
| `POST /experiments` و `GET /experiments[/{id}]` | آزمایش A/B با تخصیص قطعی مشتری، ثبت نتیجه و نرخ تبدیل هر نسخه |
| `POST /experiments/{id}/outcomes` | ثبت تبدیل و درآمد برای مشتری اختصاص‌یافته؛ نتیجه با آزمون z دو-نسبتی و p < 0.05 خلاصه می‌شود |
| `GET /forecast[/{customer_id}]` | بازده تخمینی بر پایه‌ی AOV و نرخ پذیرش فرضی هر اقدام؛ صریحاً `is_estimate` است |

## چند فروشگاهی، دفتر ارسال و سنجش

وضعیت برنامه‌ای در SQLite ذخیره می‌شود (مسیر پیش‌فرض `var/vafa.db`، قابل تغییر با `VAFA_DB_PATH`) و هر درخواست زیر یک فروشگاه اجرا می‌شود. هدر `X-Tenant-Id` فروشگاه را مشخص می‌کند؛ بدون هدر، فروشگاه `demo` استفاده می‌شود. داده‌ی هر فروشگاه جداست و شناسه‌های تکراری در فروشگاه‌های مختلف تداخل ندارند. شناسه‌ی نامعتبر پاسخ ۴۰۰ می‌گیرد.

| مسیر | کاری که انجام می‌دهد |
|---|---|
| `POST /delivery/sends` با هدر `Idempotency-Key` | ثبت ارسال در دفتر (وضعیت `queued`)؛ تکرار همان کلید همان ارسال را برمی‌گرداند |
| `GET /delivery/sends?customer_id=` | فهرست ارسال‌های ثبت‌شده |
| `GET /delivery/caps/{customer_id}` | مصرف و باقی‌مانده‌ی سقف ۴ پیام در ۳۰ روز |
| `POST /delivery/unsubscribe` و `/resubscribe` | انصراف و بازگشت به تفکیک کانال |
| `POST /campaigns/{id}/send` | ارسال کمپین تأییدشده؛ فقط `approved` مجاز است و تکرار کلید امن است |
| `GET /clv[/{customer_id}]` | ارزش طول عمر برآوردی: AOV × تعداد خرید سالانه × افق ۲ سال × (۱ − احتمال ریزش) |
| `GET /cohorts` | نرخ فعال‌بودن فعلی هر ماهِ اولین خرید (نه منحنی تاریخی؛ تاریخچه‌ی سفارش موجود نیست) |
| `GET /attribution` | درآمد افزایشی اندازه‌گیری‌شده در برابر هولداوت هر آزمایش |
| `GET /experiments/sample-size` | حجم نمونه‌ی لازم برای آزمون دو-نسبتی با توان ۸۰٪ |

قواعد دفتر ارسال جایگزین فیلد ثابت CSV می‌شوند: تعداد پیام‌های ۳۰ روز از دفتر خوانده می‌شود (و هرگز کمتر از مقدار CSV نیست)، انصراف از یک کانال همان کانال را حذف می‌کند و انصراف از همه‌ی کانال‌ها باعث `suppress` می‌شود. هیچ پیامی واقعاً ارسال نمی‌شود؛ «تحویل‌شده» یعنی در دفتر ثبت شده است.

آزمایش‌ها می‌توانند یک نسخه‌ی `holdout` داشته باشند (حداقل سه نسخه، کنترل اول). تا وقتی هر نسخه به حجم نمونه‌ی برنامه‌ریزی‌شده نرسد، هیچ نتیجه‌ای معنادار اعلام نمی‌شود.

پیش‌نویس مسئله‌های آینده با اولویت و معیار پذیرش در [`docs/future-issues.json`](docs/future-issues.json) است؛ این‌ها **در GitHub ثبت نشده‌اند**. جداسازی فروشگاه‌ها و دفتر ارسال اکنون پیاده شده‌اند، اما احراز هویت کاربر هنوز وجود ندارد: هر کسی که هدر `X-Tenant-Id` را بداند به همان فروشگاه دسترسی دارد. پیش از داده‌ی واقعی، احراز هویت و مجوز فروشگاه لازم است.

## دیدن لندینگ‌پیج

فایل `landing/index.html` یک صفحه‌ی استاتیک است؛ کافیست آن را در مرورگر خودتان باز کنید (نیازی به سرور نیست).

## چرا rule-based در فاز اول؟

خرده‌فروش به یک جعبه‌سیاه اعتماد نمی‌کند که margin و ارتباط با مشتری‌اش را دستش بدهد. هر خروجی موتور یک `reason_fa` دارد که دلیل تصمیم را شفاف توضیح می‌دهد. جزئیات کامل در [`docs/architecture.md`](docs/architecture.md).
