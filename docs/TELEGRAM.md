# Telegram bildirim kurulumu

Bu kurulumdan sonra ajan her yeni fırsatı, otomatik gönderilen demo emirlerini, dolan girişleri, kapanan işlemleri ve hataları telefonunuza mesaj olarak gönderir. Onay bekleyen her fırsatın altında **✅ Onayla** ve **✖ Reddet** düğmeleri olur: bilgisayar başında olmasanız da telefondan onay verebilirsiniz (ayrıntılar: [7. adım](#7-telefondan-onay-onayla--reddet)). Kurulum yaklaşık 5 dakika sürer.

> Düğmelere yalnızca **sizin Telegram hesabınız** basabilir (`TELEGRAM_CHAT_ID`). Başka biri basarsa bot "Yetkisiz" der ve hiçbir şey yapmaz. Komutlar (`/durum`, `/godkapat`) yalnızca botla kendi özel sohbetinizde çalışır; başkasının mesajına ya da bir gruptan yazılana bot hiç cevap vermez. Onayla, paneldeki Onayla ile aynı kontrolleri yapar. God mode Telegram'dan açılamaz; yalnızca kapatılabilir (`/godkapat`).

## 1. Botu oluşturun (@BotFather)

1. Telegram'da arama kutusuna **@BotFather** yazın. Adın yanında mavi onay işareti olan resmi hesabı açın.
2. **Başlat** (`/start`) deyin, ardından `/newbot` yazın.
3. Bota görünen bir ad verin, ör. `Trade Ajanım`.
4. Kullanıcı adı verin. Kullanıcı adı `bot` ile bitmeli ve benzersiz olmalı, ör. `adnc_trade_ajani_bot`.
5. BotFather size şu biçimde bir **token** verir: `1234567890:AAH...`. Bu token botun şifresidir; kimseyle paylaşmayın, ekran görüntüsü almayın.

## 2. Token'ı `.env` dosyasına yazın

Proje klasöründeki `.env` dosyasını Not Defteri ile açın:

```powershell
notepad C:\Users\Dell\Desktop\trading-agent\.env
```

En alttaki satırı doldurup kaydedin:

```dotenv
TELEGRAM_BOT_TOKEN=1234567890:AAH...
```

## 3. Bota bir mesaj gönderin

Telegram'da yeni botunuzu açın (BotFather'ın verdiği `t.me/...` bağlantısı), **Başlat**'a basın ve `merhaba` yazın. Bot cevap vermez; bu normal. Bu mesaj chat id'nizi bulmak için gerekiyor.

## 4. Chat id'nizi bulun

```powershell
cd C:\Users\Dell\Desktop\trading-agent
python -m tradeagent.cli telegram-chatid
```

Çıktı şöyle olur:

```
Bota yazan sohbetler (TELEGRAM_CHAT_ID olarak birini .env'e yazın):
  123456789        Ada (private)
```

Sayıyı `.env` dosyasına yazın ve kaydedin:

```dotenv
TELEGRAM_CHAT_ID=123456789
```

"Henüz mesaj yok" derse 3. adımı tekrarlayıp bir dakika sonra yeniden deneyin.

## 5. Deneme mesajı

```powershell
python -m tradeagent.cli notify-test
```

Telefonunuza "LONG BTC/USDT:USDT - TEST bildirimi" başlıklı örnek bir mesaj gelmeli. Ekranda `Gönderildi: konsol, Telegram, Windows bildirimi` yazar. `HATA: Telegram: ...` görürseniz aşağıdaki tabloya bakın.

## 6. Genel kontrol

```powershell
python -m tradeagent.cli check
```

`Telegram : tanımlı` görmelisiniz. Bu komut anahtarların değerlerini hiçbir zaman ekrana yazmaz.

## 7. Telefondan onay: Onayla / Reddet

`watch` çalışırken onay bekleyen her fırsat mesajının altında iki düğme çıkar:

- **✅ Onayla**: emri, paneldeki **Onayla** düğmesiyle *tamamen aynı yoldan* gönderir. Aynı hesap seçilir; bilet borsanın kurallarına göre yuvarlanır ve bakiyenize göre yeniden boyutlanır; sert kurallar (stop yok ya da yanlış tarafta, fiyat stop'u zaten geçmiş, borsa minimumları) yine engeller ve gönderimden hemen önce her şey bir kez daha kontrol edilir. Sonuç mesaja cevap olarak gelir: `✅ Emir gönderildi ...` (giriş, stop, hedef, miktar, risk) ya da `❌ Gönderilemedi:` ve nedenleri. `⚠ DURUM BELİRSİZ - borsayı kontrol edin` gelirse emirlerin bir kısmı ya da hepsi borsada olabilir (bağlantı koptu gibi): işlemi elle yeniden açmayın, önce borsadaki açık emirlere ve pozisyonlara bakın.
- **✖ Reddet**: bileti kapatır, hiçbir emir gönderilmez (paneldeki Reddet ile aynı).

Basıldıktan sonra düğmeler mesajdan kalkar. Bilet başka bir yoldan sonuçlandıysa (panelden onaylandı, reddedildi ya da süresi doldu) düğmeler birkaç saniye içinde kendiliğinden kalkar; eski bir düğmeye basarsanız "Bu bilet artık beklemiyor" cevabı gelir. Aynı bilete iki kez basmak, ya da siz basarken ajanın aynı bileti göndermesi, **asla iki emir açmaz**.

Gerçek para hesabındaki fırsatların başlığında **GERÇEK PARA** yazar; bu düğmeye basmak gerçek parayla emir gönderir.

Bota yazabileceğiniz komutlar:

| Komut | Ne yapar |
|---|---|
| `/durum` | Özsermaye, hedef sermayesi (hedef açıksa), açık pozisyon sayısı, god mode açık mı, onay bekleyen biletler |
| `/godkapat` | God mode'u kapatır; ajan yeniden her işlem için onay bekler. Açık pozisyonlar ve stopları yerinde kalır. |

İki cevabın sonunda `Yanıtlayan: ...` satırı, cevabı hangi makinenin (bilgisayarınız ya da sunucu) verdiğini yazar. Beklemediğiniz bir makine görürseniz bot iki yerde dinleniyordur (aşağıya bakın).

God mode'u **açan** bir Telegram komutu bilerek yoktur; açmak yalnızca bilgisayardaki panelden yapılır.

### Botu yalnızca bir yerde çalıştırın

Düğmeleri `watch` kendisi dinler (ayrı bir şey başlatmanız gerekmez). Aynı bot iki yerde dinlenirse (ör. hem bu bilgisayarda hem bir sunucuda) bir basış ya da `/godkapat` ikisinden **rastgele birine** gider: öbür makinedeki bilet onaylanmaz, öbür makinedeki god mode kapanmaz. Bu durumda:

- kayıtta şu satır görünür: *"Bu bot başka bir bilgisayarda/sunucuda da çalışıyor; yalnızca bir yerde çalıştırın"*;
- Telegram'a (saatte en fazla bir kez) `⚠ DİKKAT: bu bot iki yerde dinleniyor` mesajı gelir; mesajı hangi makinenin gönderdiği yazar.

Birini kapatın. Aynı klasörde (`data_dir`) ikinci bir dinleyici zaten başlamaz: ikinci `watch` ya da `telegram-bot` bunu söyler ve dinlemez.

Ajan sunucuda çalışıyorsa, bilgisayardaki `.env` dosyasına şunu yazın; bu bilgisayar o zaman botu hiç dinlemez (`watch` ve `telegram-bot` dinleyiciyi başlatmaz):

```
TELEGRAM_POLLER=false
```

`Send-ToServer.ps1` bu `.env`'i sunucuya da kopyalar; sunucudaki servis bu satırı yok sayar ve dinlemeye devam eder (`deploy/systemd/tradeagent-watch.service`: `TELEGRAM_POLLER=true`). Bilgisayara geri döndüğünüzde (`Disable-LocalWatch.ps1 -Enable`) satırı silin ya da `true` yapın.

Düğmeleri ayrı bir servis olarak dinlemek isterseniz (ör. sunucuda `watch` ile yan yana):

```powershell
python -m tradeagent.cli telegram-bot --live
python -m tradeagent.cli watch --universe --live --no-telegram-bot
```

`watch --once` (Görev Zamanlayıcı) düğmeleri dinlemez; o kullanımda `telegram-bot` komutunu ayrıca çalıştırın. Düğmeleri tamamen kapatmak için `.env` dosyasına `TELEGRAM_APPROVALS=false` yazın; o zaman mesajlar düğmesiz gelir.

## Sorun giderme

| Belirti | Neden ve çözüm |
|---|---|
| `API reddetti: Unauthorized` | Token yanlış veya eksik kopyalandı. BotFather'da `/mybots` → bot → **API Token** ile tekrar kopyalayın. |
| `API reddetti: Bad Request: chat not found` | Chat id yanlış ya da bota hiç `Başlat` denmedi. 3. ve 4. adımları tekrarlayın. |
| `Forbidden: the bot can't send messages to the bot` | `TELEGRAM_CHAT_ID` olarak botun kendi numarası (token'daki `:` işaretinden önceki sayı) yazılmış. 4. adımdaki `telegram-chatid` çıktısındaki sizin numaranızı yazın. |
| `Forbidden: bot was blocked by the user` | Botu engellemişsiniz. Sohbeti açıp **Engeli kaldır** deyin. |
| `gönderilemedi (URLError ...)` | İnternet bağlantısı veya güvenlik duvarı `api.telegram.org` adresini engelliyor. |
| Mesaj gelmiyor ama hata da yok | `.env` dosyası `config.yaml` ile aynı klasörde mi? Dosyayı kaydettiniz mi? `check` ile kontrol edin. |
| Düğmeler çıkmıyor | `TELEGRAM_APPROVALS=false` mı? `TELEGRAM_CHAT_ID` bir grup numarası mı (eksiyle başlar)? Onay yalnızca kendi özel sohbetinizden verilir. Otomatik gönderilen (demo otomatik, god mode) emirlerde düğme olmaz. |
| Düğmeye basınca bir şey olmuyor | `watch` (ya da `telegram-bot`) çalışmıyor; ya da `watch --once` kullanıyorsunuz. Bilgisayar kapalıysa düğmeler cevapsız kalır. |
| Kayıtta "başka bir bilgisayarda/sunucuda da çalışıyor" ya da Telegram'da "bu bot iki yerde dinleniyor" | Aynı bot iki yerde dinleniyor; birini kapatın ya da dinlememesi gereken makinede `.env`'e `TELEGRAM_POLLER=false` yazın (yukarıdaki 7. adım). |
| "bu klasörü (data_dir) başka bir süreç zaten dinliyor" | Bu bilgisayarda başka bir `watch` ya da `telegram-bot` zaten çalışıyor; düğmeleri o dinler. Fazlasını kapatın (Görev Yöneticisi ya da `Disable-LocalWatch.ps1`). |

## Güvenlik

- Token sızdıysa BotFather'da `/revoke` ile hemen yenileyin ve `.env` dosyasını güncelleyin. Token'ı bilen biri botu dinleyebilir ama düğmeler yine yalnızca sizin hesabınızdan gelen basışlarda çalışır.
- Telefonunuzu kilitli tutun: Telegram'ınızı açabilen biri **Onayla**'ya da basabilir.
- `.env` dosyası `.gitignore` sayesinde GitHub'a gönderilmez.
- Bildirimler fiyat, miktar ve bakiye bilgisi içerir. Botu bir gruba eklemeyin; yalnızca kendi özel sohbetinizi kullanın.
