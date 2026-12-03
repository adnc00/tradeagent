# Değişiklik günlüğü

Biçim [Keep a Changelog](https://keepachangelog.com/tr-TR/1.1.0/), sürümler [SemVer](https://semver.org/lang/tr/).

## [0.13.1] - 2026-12-03

### Düzeltildi
- İzleme her taramada `DivisionByZero` hatasıyla duruyordu: Binance demo bazı pariteleri (ör. ELSA) fiyat adımı 0 ile listeliyor ve fiyat yuvarlama sıfıra bölüyordu. Adımı 0 olan pariteler yuvarlanmadan geçer; ayrıca tek bir biletin hatası artık o turdaki diğer biletleri durdurmaz (bilet atlanır, sonraki taramada yeniden denenir).
- Hedefe ayrılan sermaye bittiğinde (başlangıç + hesabın gerçekleşen net K/Z'si sıfır ya da eksi) her bilet anlaşılmaz bir "Hesap özsermayesi geçersiz" nedeniyle reddediliyordu. Artık Telegram'a bir kez açık bir mesaj gider: rakamlar, elle yapılan işlemlerin de sayıldığı ve yeni dönem için `goal.since` tarihinin güncellenmesi.

## [0.13.0] - 2026-12-03

### Eklendi
- **Benzer mum taraması** (videodaki yöntem): son 2-5 kapanmış mumun şekli (ATR'ye göre ölçeklenmiş) yerel geçmişte aranır; en yakın benzerlerin ardından fiyatın ne yaptığı ölçülür (hedefe stoptan önce gitme oranı, en kötü ters hareket, beklenti R cinsinden).
- `tradeagent history`: kapanmış mumları `data/history.sqlite` dosyasına indirir (`--symbols` ya da `--universe`, `--tf 5m,15m,30m,1h,4h`, `--bars`, varsayılan 30.000 mum). Yarıda kalırsa tekrar çalıştırınca yalnızca eksik mumları indirir; `watch` her turda yalnızca yeni kapanan mumları ekler.
- **ICT filtresi** (`analog.filter_ict`): ICT bileti, benzerleri bu biletin kendi stop ve hedef mesafesiyle başabaş oranından daha seyrek hedefe gittiyse reddedilir; nedeni Türkçe yazılır. Geçmiş yoksa bilet bir notla geçer.
- **Ayrı strateji** (`analog.strategy`, kodda varsayılan kapalı; örnek ayarda açık): benzerlerin yeterince çoğu aynı yöne gittiyse kapanış fiyatından bilet açılır. Stop geçmişten ölçülür (kârla biten benzerlerin %90'ının gördüğü en kötü ters hareketin biraz dışı), hedef küçük ve gerçekçi (benzerlerin ortanca lehe hareketi). Aynı mum kapanışı bir kez değerlendirilir; sembol başına tek bilet, `max_open_positions` sınırı.
- **İz süren stop** (strateji biletleri): fiyat aktivasyon seviyesini geçince borsada `TRAILING_STOP_MARKET` emri kârı takip eder; paper hesap aynı kuralı mum mum uygular.
- `tradeagent analog-backtest`: yalnızca o ana kadarki mumlarla (geleceğe bakmadan) yürüyen geri test; işlem sayısı, kazanma oranı, ortalama R, toplam, maksimum drawdown, çıkış nedenleri. 30'dan az işlemde açık uyarı.
- Açıklama ve panel: "Geçmişte benzer mumlar" adımı, önizlemede "Geçmiş benzerler" satırı, grafikte iz süren stop çizgisi ve grafiğin altında **Benzerler**: en yakın geçmiş anların küçük grafikleri (yeşil çerçeve: işlemin yönüne gitti, kırmızı: ters gitti).

### Değişti
- Strateji biletlerinin stopları kısa olduğundan, tam risk payı için gereken teminat hesabı aşarsa bilet hesabın taşıyabileceği en büyük miktarla açılır; risk o zaman `risk_pct`'nin altında kalır, hiçbir zaman üstüne çıkmaz.

## [0.12.0] - 2026-11-27

### Eklendi
- **7/24 sunucu kiti** (bilgisayar kapalıyken de çalışma): `deploy/install.sh` bir Linux VPS'i (Hostinger KVM, Ubuntu 24.04/22.04) tek komutla kurar: saat eşitleme, Python 3.14, `tradeagent` kullanıcısı, özel depo için salt okunur GitHub deploy key, yalnızca SSH'a izin veren güvenlik duvarı, otomatik güvenlik güncellemeleri. `config.yaml` ve `.env` yüklenmeden servisleri başlatmaz.
- systemd servisleri: `tradeagent-watch` (Windows görevindeki `watch` komutunun aynısı) ve `tradeagent-panel` (yalnızca 127.0.0.1:8765); açılışta kendiliğinden başlar, çökünce 15 sn sonra yeniden başlar, kayıtlar journald'da. `deploy/update.sh` (güncelle ve yeniden başlat), `deploy/backup.sh` + günlük zamanlayıcı (journal yedeği, 14 gün).
- Windows yardımcıları: `scripts/Send-ToServer.ps1` (ayarları ve journal'ı SSH ile yükler; sunucudaki journal'ın üzerine kendiliğinden yazmaz), `scripts/Open-ServerPanel.ps1` (sunucudaki paneli SSH tüneliyle açar), `scripts/Disable-LocalWatch.ps1` (bilgisayardaki izleme görevini kapatır).
- Rehber: `docs/SUNUCU.md` (yeni başlayanlar için adım adım).
- **Borsada gerçekleşen kâr/zarar** (Geçmiş sayfası): Binance hesabının gelir geçmişinden (gerçekleşen K/Z, komisyon, funding) her kapanış; kaynağı (Ajan / Panelden elle / Binance'ta elle) ve kısmi kapanış rozetiyle, altında Kâr/zarar, Komisyon, Funding ve Net toplamları. Borsa okunamazsa ajanın günlüğü gösterilir ve nedeni yazılır.
- **Adım adım ilerleme** (Hedef kartı): her kapanıştan sonraki sermayeyi basamak basamak çizen küçük grafik, başlangıç ve hedef çizgileri, "N kapanış · K kazanç · Z kayıp" özeti.
- **Kademeli kâr alma**: hedefe tek seferde değil adım adım gidilir. Fiyat 1R lehe gidince pozisyonun yarısı kârla kapanır (`execution.partial_exit_pct` %50, `execution.partial_exit_r` 1.0; 0 = kapalı), kalanı hedefe kadar devam eder. İlk kâr alınınca stop girişe (komisyon dahil) çekilir (`execution.breakeven_after_partial`); kalan pozisyon artık zarar etmez. Binance'te ayrı bir reduce-only kâr emri (`tp1`) girişten önce konur; `watch` stop'u taşır ve Telegram'a "Kısmi kâr alındı" bildirimi gönderir. Fiyat girişin gerisindeyse eski stop yerinde kalır ve bir sonraki turda yeniden denenir. Paper simülasyonu da aynı şekilde çalışır. Pozisyon çok küçükse ikiye bölünemez ve tek hedef kullanılır.
- Onay penceresinde "Kademeli kâr" satırı ve "Neden bu işlem?" açıklamasında "Kademeli kâr alma" adımı.
- Grafikte kurulumun gerekçesi çizilir: süpürülen likidite (sarı kesikli, süpürmenin ucunda halka), yön değişimi (MSS, mor kesikli), FVG kutusu, giriş, stop, hedef, varsa kısmi kâr ve likidasyon; sağda kırmızı risk ve yeşil kazanç alanı. Grafiğin altında her işaretin tek satırlık açıklaması ve "Çizimleri göster" kutusu. Pozisyonlar sayfasındaki grafik de bu çizimleri kullanır.
- `/api/candles` isteğe bağlı `ticket_id` alır ve biletin seviyelerini (`levels`) döndürür.
- **Telegram'dan onay**: onay bekleyen her fırsat mesajının altında **✅ Onayla** / **✖ Reddet** düğmeleri. Onayla, panelin tek tık onayıyla aynı yoldan gönderir (aynı hesap, sert kurallar, bayat bilet ve gönderim öncesi son kontrol); sonuç mesaja cevap olarak gelir. Yalnızca `TELEGRAM_CHAT_ID`'deki kendi hesabınızın basışı işlenir, başkasına "Yetkisiz" denir. Aynı bilet iki kez gönderilmez (watch ile ortak kilit + journal'da son durum kontrolü). Başka yoldan sonuçlanan biletlerin düğmeleri kendiliğinden kalkar. Gerçek para hesabındaki fırsatların başlığında "GERÇEK PARA" yazar.
- Bot komutları: `/durum` (özsermaye, hedef sermayesi, açık pozisyonlar, god mode, bekleyen biletler) ve `/godkapat`. God mode'u açan bir Telegram komutu yoktur.

### Değişti
- Sanal hesap (hedef), god mode sermayesi ve hedef ilerlemesi artık yalnız ajanın biletlerini değil, hesaptaki tüm gerçekleşen kâr/zararı sayar: Binance'ta elle yapılan işlemler, kısmi kapanışlar, komisyon ve funding dahil. Borsa bu bilgiyi veremezse eskisi gibi ajanın günlüğü kullanılır.
- R tabanlı istatistikler "ajan biletleri" olarak etiketlendi; Geçmiş'teki bilet listesi "Ajan biletleri" oldu.
- Panelden hedef değiştirilirken açık bir `tp1` emri yerinde kalır; yeni hedef yalnızca kalan miktarı kapsar.
- Kısmi kâr + girişte stop ile biten işlemler geçmişte "kademeli kâr" olarak görünür.
- God mode anahtarı yeniden tasarlandı: saydam bir kutuda solda insan (normal), sağda şeytan (god) simgesi; açıkken parlak kırmızı. Yanında "Normal" / "GOD" yazısı.
- `tradeagent telegram-bot [--live]`: yalnızca düğmeleri dinler (ayrı servis veya deneme); `watch --no-telegram-bot` ile birlikte kullanılır. `.env`: `TELEGRAM_APPROVALS=false` düğmeleri kapatır.
- `watch`, Telegram tanımlıysa düğmeleri kendisi dinler (`--once` hariç). Aynı bot iki yerde dinlenirse açık bir uyarı yazılır ve yeniden denenir.

### Düzeltildi
- Hesabın gerçekleşen kâr/zararı artık journal'da kalıcı tutulur (`income_events`): ilk okuma Binance'ın verdiği son 3 ayı alır, sonrakiler yalnız yeni satırları (kısa bir örtüşmeyle, tekrarlar atlanır). 3 aydan eski kapanışlar artık sermayeden düşmez; hedef başlangıcı boşken kayan "son 90 gün" penceresi yok.
- Her hesap için tek kaynak: kayıt hedef başlangıcını kapsıyorsa o, kapsamıyorsa (başlangıç 3 aydan eski) ajanın günlüğü kullanılır ve nedeni yazılır. Borsa bir kez okunamazsa kaynak değişmez, son başarılı okumadaki kayıt kullanılır ve uyarı gösterilir.
- God mode, kâr/zarar kaynağı değiştiğinde (ör. borsa ilk kez okunabildiğinde) o turda fren/kilit kararı vermez; zirve ve taban yeni kaynağa göre yeniden kurulur.
- Borsa gelir geçmişi sayfalanırken aynı milisaniyeyi paylaşan satırlar (aynı dolumun K/Z'si ve komisyonu) atlanmıyor; sayfa sınırı aşılırsa eksik toplam yerine hata verilir.
- Panel ve sanal hesap Binance'ı en fazla dakikada bir sorar (önceden her yenilemede, sınırsız büyüyen bir önbellekle).
- BNB ile ödenen komisyonlar artık düşmüyor: o anki BNB/USDT fiyatıyla yaklaşık USDT'ye çevrilir; fiyat yoksa "BNB komisyonu ayrı" olarak gösterilir.
- Geçmiş'teki her kapanışın net K/Z'si pozisyonun açılış komisyonunu da içerir; kazanç/kayıp sayısı bununla hesaplanır.
- Telegram `/durum` hedef sermayesini panelle aynı kaynaktan (Binance gelir geçmişi) okur.
- God mode kartı ve açma penceresi, ayrılan sermayenin hesaptaki tüm işlemleri (elle açılanlar dahil) saydığını ve frenin hesaptaki bütün pozisyonları kapattığını açıkça yazar.
- `/godkapat` ya da panelden kapatılan god mode, izleme o sırada hesabı okuyorsa kendiliğinden yeniden açılabiliyor ve ajan onaysız gerçek emir gönderebiliyordu. God mode durumu artık her süreçte ortak bir dosya kilidiyle güncellenir; izleme kilit içinde durumu yeniden okur ve kapalıysa ya da yeni bir oturum başladıysa hiçbir şey yazmaz. Onaysız gönderimden hemen önce god mode bir kez daha okunur; kapatılmışsa emir gitmez, bilet onaya düşer.
- Telegram'dan (ya da panelden) onaylanan bir emir gönderilirken izlemenin "pozisyonu kalmayan koruyucu emir" temizliği, giriş henüz gitmeden konan stop ve hedefi iptal edebiliyordu (pozisyon stopsuz kalabilirdi). Temizlik artık gönderim kilidi altında çalışır ve journal'da gönderiliyor / gönderildi / belirsiz görünen biletlerin sembollerine dokunmaz.
- Telegram botu iki yerde dinlenince basışlar ve `/godkapat` yanlış makineye gidebiliyordu: aynı klasörde ikinci dinleyici artık başlamaz; başka bir makinede de dinleniyorsa Telegram'a (saatte en fazla bir kez) makine adıyla uyarı gelir; `/durum` ve `/godkapat` cevabı hangi makinenin verdiğini yazar. Yeni `.env` ayarı `TELEGRAM_POLLER=false`: bu makine botu dinlemez (sunucudaki servis bu satırı yok sayar). `install-watch-task.ps1` görevi yeniden kurarken ya da kaldırırken arkada kalan eski `watch` sürecini de durdurur.
- Telegram onayında emir durumu belirsiz kaldığında (bağlantı koptu, journal'a yazılamadı) cevap artık "Gönderilemedi" değil "DURUM BELİRSİZ - borsayı kontrol edin"; gönderilen emirler listelenir.
- `/durum` ve diğer komutlar yalnızca botla kendi özel sohbetinizde çalışır; bir gruptan ya da başkasından gelen mesaja bot hiç cevap vermez (hesap bilgisi gruba gitmez).
- Giriş dolmadan fiyat ilk kâr hedefine (`tp1`) ulaşırsa giriş ve koruyucu emirler iptal edilir (hedef 1'de olduğu gibi). Önceden borsadaki `tp1` emri pozisyon yokken tetiklenip boşa gidiyor, giriş sonradan dolunca pozisyonun yarısı kâr emri olmadan kalıyordu. Paper simülasyonu da aynı kuralı uygular.
- Tetiklenen ama hiçbir şey kapatmayan bir `tp1` emri artık "Kısmi kâr alındı" sayılmaz: yalnızca borsanın bildirdiği gerçekleşen miktar sayılır; bildirilmezse pozisyonun gerçekten küçüldüğü kontrol edilir. Sahte bildirim gitmez, stop boşuna taşınmaz.
- Fiyatı `tp1`'i zaten geçmiş (ama hedefe ulaşmamış) bir bilet gönderilmez ve nedeni yazılır. Önceden borsa `tp1` emrini reddediyor (-2021), bütün bilet geri alınıyordu; god mode her taramada yeniden deniyordu.
- Kısmi kârdan sonra stop girişe çekilirken borsada iki stop varsa en iyisine bakılır; kullanıcının yükselttiği daha iyi stop artık iptal edilmez.
- Grafikteki "Kısmi kâr" çizgisi: elle açılan (Yeni işlem) biletlerde de çizilir, onay penceresi kendi hesapladığı `tp1`'i grafiğe verir; gönderilmiş biletlerde borsaya konan (tick'e yuvarlanmış) `tp1` çizilir ve `tp1` dolunca kalkar.
- Sunucudaki `tradeagent-watch` servisi gerçek para hesabında da çalışır: `--demo-auto` servisten çıkarıldı (bildirim modu; god mode açıksa yine onaysız gönderir). Önceden ajan başlamayı reddediyor, servis 15 sn'de bir sessizce yeniden deniyor, tarama, Telegram düğmeleri ve god mode freni hiç çalışmıyordu. Başlamayı reddetme (çıkış kodu 2) artık yeniden denenmez; servis `failed` görünür.
- `update.sh` ve `Send-ToServer.ps1`, servisleri yeniden başlattıktan sonra çalıştıklarını kontrol eder; çalışmayan servisin son kayıt satırlarını yazar ve hata ile biter.
- `Send-ToServer.ps1`, `config.yaml`'da `data_dir: data` satırı yoksa yüklemeyi reddeder (önceden geçiyordu ve servisler yazamadıkları bir klasör yüzünden başlayamıyordu).
- `Send-ToServer.ps1` Telegram durumunu (`telegram_offset.json`, `telegram_buttons.json`) da yükler; sunucu bilgisayarın işlediği bir düğme basışını yeniden işlemez. Yüklenen veri sunucudaki durumu bütünüyle değiştirir: eski `god_mode.json` veya Telegram durumu yeni journal'ın yanında kalmaz.
- Bilgisayara geri dönme adımları yalnızca journal'ı değil sunucudaki `data/` klasörünün tamamını alır; eski `god_mode.json` god mode'u eski hâliyle geri getirmez.
- SSH parola girişini kapatma adımı Ubuntu bulut görüntülerinde de çalışır (`00-yalnizca-anahtar.conf`; `50-cloud-init.conf` önceden onu geçersiz kılıyordu) ve `sshd -T` ile doğrulanır.
- `install.sh` güvenlik duvarında `ssh.socket`'in dinlediği portu ve o anki SSH bağlantısının portunu da açar; özel bir SSH portundaki bağlantı kopmaz.

## [0.11.0] - 2026-11-26

### Eklendi
- **God mode** (panelin üstündeki anahtar): açıkken ajan onay beklemeden işlem açar (demo ve gerçek para). Korumalar: stop zorunlu, yalnızca ayrılan sermaye, hedefe kadar iflas freni (`god.brake_pct` %50), hedeften sonra yükselen kâr kilidi (`god.post_target_tolerance_pct` %10, `god.trail_pct` %12), isteğe bağlı üst hedef (`god.stretch_target`). Tabana inilince tüm pozisyonlar kapatılır, god mode kapanır ve Telegram'a bildirilir. Genel bakış'ta God mode kartı.
- **Neden bu işlem?**: her bilet için yeni başlayanlara adım adım açıklama (trend, likidite süpürmesi, MSS, FVG girişi, stop ve hedefin nedeni, R, riskler); onay penceresinde ve Telegram'da.

### Değişti
- Panelde onay tek tıklama (`ONAY` yazmak yok); kapat, stop/hedef ve acil durdur da tıklamayla.
- Panelden onaylanan/elle açılan işlemlerde risk kuralları uyarıdır, engellemez; yalnızca sert kurallar (stop yok/yanlış tarafta, fiyat stop'u geçmiş, spot short, geçersiz değerler, borsa minimumları) engeller.

## [0.10.0] - 2026-11-26

### Değişti
- Panel sayfalara bölündü: Genel bakış, Onay bekleyenler, Pozisyonlar, Bildirimler, Geçmiş. Menü sayfayı değiştirir (kaydırmaz); onay bekleyen bilet ve açık pozisyon sayıları menüde rozet olarak görünür (stop'u olmayan pozisyon varsa rozet vurgulanır).

### Düzeltildi
- Aynı coinde ikinci bilet (ör. 5m ve 15m aynı anda) artık "otomatik emir sorunu" uyarısı üretmez: açık pozisyon/emir kontrolü bilet hazırlanırken yapılır ve bilet sessizce elenir.
- Demo hesapta listelenmeyen coinler (genel sıralamada olup demo borsada olmayanlar) taramadan çıkarılır; bir coinin eksikliği artık bütün turu "izleme hatası"na düşürmez.

## [0.9.0] - 2026-11-26

### Eklendi
- Panelde **Borsadaki pozisyonlar**: borsadaki tüm pozisyonlar (ajanın, panelden ya da Binance ekranından açılmış) anlık fiyat, K/Z, kaldıraç, likidasyon, stop ve hedefle; **Kapat**, **Yarısını kapat** (reduce-only piyasa emri) ve **Stop/Hedef** (yeni koruma önce konur, sonra eskisi iptal edilir). Stop'u olmayan pozisyon kırmızı "Stop yok" ile işaretlenir. Gerçek para hesabında bu işlemler `ONAY` ister.
- Onay, kapatma ve stop/hedef pencerelerinde mum grafiği (5m/15m/1h/4h) ve giriş, stop, hedef, likidasyon çizgileri.
- `watch`, pozisyonu kalmamış sembollerdeki artık reduce-only emirleri temizler.

### Düzeltildi
- "Fiyat girişe gelmeden hedefe ulaştı" iptali, emir gönderilmeden önceki fiyat hareketini de sayıyordu (gönderimden önce açılmış 5 dakikalık mum); artık yalnızca gönderimden sonra açılan 1 dakikalık mumlar sayılır.
- Panel önizlemesi ~14 sn sürüyordu: borsa bağlantısı panel boyunca tutulur ve önizlemede her biletin borsa eşitlemesi atlanır (açık risk yalnızca fazla sayılabilir).

## [0.8.0] - 2026-11-26

### Eklendi
- Panelde bilet düzenleme (giriş, stop, hedef, risk %, kaldıraç) ve **Yeni işlem** formu (kendi long/short işleminiz; fiyatı getir, önizle, `ONAY`). Düzenlenen ve elle açılan biletler taramada üzerine yazılmaz. Rehber: `docs/ELLE-ISLEM.md`.
- `risk.max_group_risk_pct`: aynı yöndeki korelasyonlu grubun toplam açık riski (0 = eski davranış, grup tek pozisyon).
- `risk.margin_per_trade_pct`: futures'ta kaldıraç, bir işlemin teminatı bakiyenin bu payını aşmayacak kadar otomatik yükselir (en fazla `max_leverage`).
- `--tf` birden çok zaman dilimi alır (`5m,15m`); izleme en kısa zaman diliminde uyanır.
- Binance bir coinin kaldıraç üst sınırını aşan isteği reddederse (-4028) kaldıraç o coinin sınırına indirilip bir kez daha denenir (risk aynı kalır, likidasyon uzaklaşır).

## [0.7.0] - 2026-11-26

### Eklendi
- `goal` ayarı (küçük hesap provası): demo/canlı hesap `start_capital` + `since`'ten beri kapanan işlemlerin net K/Z'si kadar sanal özsermayeyle boyutlanır ve risk sınırları buna göre ölçülür (gerçek bakiyeyi aşmaz). `watch` sanal özsermayeyi de kaydeder.
- Panelde **Hedef** kartı: sanal özsermaye, ilerleme, net K/Z, işlem sayısı, beklenti ve hedefe tahmini işlem sayısı.

### Değişti
- Örnek ayarda komisyon %0,05 (Binance USDⓈ-M taker); önceki %0,1 R'yi olduğundan kötü gösteriyordu.

## [0.6.0] - 2026-11-26

### Eklendi
- `watch` her turda demo/canlı hesabın özsermayesini kaydeder (günlük/haftalık kayıp sınırları gün başından ölçülür); panel, bağlı olduğu hesabın özsermayesini gösterir.
- Binance USDⓈ-M (demo/canlı) işlem sonuçları: kapanan biletin net K/Z'si, R'si, çıkış fiyatı ve nedeni borsanın işlem geçmişinden journal'a yazılır; hiç dolmamış girişler "iptal" olur. `watch`, sonucu bilinmeyen kapanmış biletleri her turda doldurur.

### Düzeltildi
- Panel, eski bir panel işleminin yeni sayfayı sunduğunu (sürüm uyuşmazlığı) fark eder ve "paneli yeniden başlatın" der; çizim hatası bağlantı hatası gibi gösterilmez.

## [0.5.0] - 2026-11-25

### Eklendi
- Panelden kontrol: "Onay bekleyenler" kuyruğu (İncele ve onayla: tam bilet önizlemesi, `ONAY` yazarak gönderim; Reddet), açık emirlerde "Girişi iptal et", üst çubukta "Acil durdur" (`ONAY`). Sunucu tarafında terminalle aynı kontroller; gizli sayfa anahtarı, Origin ve JSON zorunlu; işlemler sırayla.
- `panel --live`: panel işlemleri canlı/demo hesaba gider (ayrıca `mode: live`).

### Düzeltildi
- Paneldeki "Onay bekliyor" yalnızca süresi dolmamış biletlerde; eskiler "Süresi doldu". Kuyrukta R:R komisyon dahil.

## [0.4.0] - 2026-11-25

### Değişti
- Bayat bilet koruması tek yönlü: fiyat hedef yönünde girişten uzaksa limit giriş bekleyebilir; yalnızca girişin stop yönünde `ticket_max_deviation_pct`'den fazla geçilmesi bileti bayatlatır. Fiyat hedef 1'e zaten ulaştıysa bilet reddedilir.

### Eklendi
- Dolmayan girişlerin süresi: `execution.entry_expiry_minutes` (120 dk) içinde dolmayan ya da fiyat önce hedef 1'e ulaştığı için anlamını yitiren girişler `watch` tarafından iptal edilir ve bildirilir. Giriş iptal sırasında dolmuşsa koruyucu emirler yerinde bırakılır.
- Futures stop ve take-profit emirleri artık reduce-only ve bilet miktarıyla gönderilir: Binance, `closePosition` emirlerini açık pozisyon yokken reddediyordu (-4509), bu yüzden demo hesapta hiçbir bilet gönderilemiyordu (giriş de gönderilmedi; korumasız pozisyon oluşmadı).
- `universe.coins_only` (varsayılan açık): Binance'ın hisse/emtia/endeks vadelileri taranmaz (TradFi emirleri -4411 ile reddediliyordu).
- Demo/canlı hesapta dolan giriş tespit edilir ve "giriş doldu" bildirilir; başarılı otomatik gönderim, önceki bir hata bildirimi olsa da her zaman bildirilir.
- Gönderilmekte olan (`submitting`) bilet eşitleme sırasında kapatılmaz (yarım yerleştirilmiş stop korunur).
- Saat farkı telafisi (Binance -1021), `check --live` saat kontrolü, Telegram hatalarında API açıklaması, satır tamponlu kayıt.

## [0.3.0] - 2026-11-25

### Eklendi
- `--universe` (`scan`, `watch`): Binance'taki tüm pariteleri 24s hacme göre tarar; `universe` ayar bölümü (`quote`, `top`, `min_quote_volume`, `exclude`), `--top`.
- `risk.allowlist` desen kabul eder (ör. `'*/USDT:USDT'`).
- `panel`: salt okunur yerel canlı panel (izleme durumu, performans, R eğrisi, risk tavanı, pozisyonlar, bildirimler, biletler).
- `check`, `notify-test`, `telegram-chatid` komutları.
- `docs/TELEGRAM.md` ve `docs/DEMO-HESAP.md` kurulum rehberleri.
- İzleme her turda `data/watch_status.json` durum dosyasını ve `data/alerts.jsonl` bildirim kaydını yazar.
- Görev Zamanlayıcı betiğine `-Universe` ve `-Top`.

## [0.2.0] - 2026-11-25

### Eklendi
- `watch` komutu: her mum kapanışında uyanıp tarar, yeni biletleri bildirir; giriş dolduğunda ve işlem kapandığında haber verir. Hata olursa durmaz.
- Bildirim içeriği: yön, seviyeler, miktar, kaldıraç/likidasyon, risk tutarı ve özsermaye yüzdesi, hedefte kazanç (komisyon dahil), başabaş kazanma oranı, journal'dan beklenen değer, geçerlilik saati ve onay komutu.
- Bildirim kanalları: konsol, Telegram (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`), Windows masaüstü bildirimi (`--no-desktop` ile kapatılır).
- `watch --demo-auto`: yalnızca demo/paper hesaplarda onaysız gönderim; gerçek para hedefinde başlamadan reddeder, gönderim anında broker'ın demo olduğunu ayrıca kontrol eder.
- `scripts/install-watch-task.ps1`: Windows Görev Zamanlayıcı kurulumu (oturum açınca başlar, çökerse yeniden başlar).
- Journal'da `notifications` tablosu (aynı bilet iki kez bildirilmez).
- LICENSE (MIT), SECURITY.md, CHANGELOG.md, GitHub Actions test iş akışı.

### Değişti
- Ayar dosyası önce bulunduğunuz klasördeki `config.yaml` olarak aranır; örnek ayarda `data_dir: data` (proje klasörüne göre).
- `scan` ve `execute` iç mantığı `run_scan` ve `send_confirmed` fonksiyonlarına ayrıldı (davranış aynı).

## [0.1.0] - 2026-11-20

### Eklendi
- İlk sürüm: ICT/SMC tarayıcı, risk motoru, paper/Binance USDⓈ-M/Alpaca broker'ları, SQLite journal, `scan`, `plan`, `execute` (ONAY), `positions`, `kill`, `stats`, `risk-calc`.
