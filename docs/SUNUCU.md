# 7/24 sunucuda çalıştırma (Hostinger VPS)

Bu rehberin sonunda ajan, **bilgisayarınız kapalıyken de** internetteki küçük bir sunucuda gece gündüz çalışır: piyasayı tarar, fırsatları kaçırmaz, Telegram'dan haber verir. Sunucu kapanıp açılsa bile ajan kendiliğinden yeniden başlar.

**Sizin yapacağınız:** Hostinger'da VPS'i seçip ödemek ve aşağıdaki komutları sırayla kopyalayıp yapıştırmak. Kurulumun geri kalanını (Python, güvenlik duvarı, otomatik başlatma, yedekleme) hazır betikler yapar. Toplam süre yaklaşık 30-45 dakikadır.

> Komutlardaki `SUNUCU_IP` yazan yerlere kendi sunucunuzun IP adresini yazın (ör. `203.0.113.10`). Bu adresi hPanel'de VPS sayfasında görürsünüz.

## İçindekiler

1. [VPS nedir, neden paylaşımlı hosting olmaz?](#1-vps-nedir-neden-paylaşımlı-hosting-olmaz)
2. [Hostinger'da VPS seçmek](#2-hostingerda-vps-seçmek)
3. [Bilgisayarınızda SSH anahtarı oluşturmak](#3-bilgisayarınızda-ssh-anahtarı-oluşturmak)
4. [Sunucuya ilk bağlantı](#4-sunucuya-ilk-bağlantı)
5. [Kurulum betiği (install.sh)](#5-kurulum-betiği-installsh)
6. [GitHub deploy key](#6-github-deploy-key)
7. [Bilgisayardaki izlemeyi kapatmak](#7-bilgisayardaki-izlemeyi-kapatmak)
8. [Ayarları ve işlem geçmişini sunucuya taşımak](#8-ayarları-ve-işlem-geçmişini-sunucuya-taşımak)
9. [Binance API anahtarına sunucu IP'si](#9-binance-api-anahtarına-sunucu-ipsi)
10. [Kayıtları izlemek](#10-kayıtları-izlemek)
11. [Paneli açmak](#11-paneli-açmak)
12. [Güncelleme](#12-güncelleme)
13. [Yedekler](#13-yedekler)
14. [Sunucu yeniden başlarsa](#14-sunucu-yeniden-başlarsa)
15. [İzleme komutunu değiştirmek](#15-izleme-komutunu-değiştirmek)
16. [Güvenlik](#16-güvenlik)
17. [Maliyet](#17-maliyet)
18. [Sorun giderme ve bilgisayara geri dönmek](#18-sorun-giderme-ve-bilgisayara-geri-dönmek)

## 1. VPS nedir, neden paylaşımlı hosting olmaz?

**VPS** (sanal özel sunucu), bir veri merkezinde 7/24 açık duran, size ait küçük bir Linux bilgisayardır. Ekranı yoktur; ona kendi bilgisayarınızdan **SSH** denen şifreli bir bağlantıyla komut yazarsınız. Tam yetkiniz (root) vardır: istediğiniz programı kurar ve sürekli çalıştırırsınız.

Hostinger'ın **paylaşımlı web hosting** paketleri (Premium, Business Web Hosting gibi) ise web siteleri içindir. Orada arka planda sürekli çalışan bir Python programı tutamazsınız: uzun süren süreçler kısa sürede kapatılır, otomatik başlatma (systemd) ve tam yetki yoktur. Bu yüzden ajan için **VPS (KVM)** gerekir. Hesabınızda paylaşımlı hosting varsa ona dokunmanız gerekmez; VPS ayrı bir üründür.

## 2. Hostinger'da VPS seçmek

1. Hostinger'a giriş yapın ve **VPS** bölümünden bir **KVM VPS** planı seçin.
2. **Plan:** en küçük plan yeter. 1 vCPU / 4 GB RAM bu ajan için fazlasıyla yeterlidir.
3. **Konum (location):** Avrupa'da size en yakın merkezi seçin. **Finlandiya** uygundur; Binance'a erişim sorunsuzdur. ABD konumlarını seçmeyin: Binance ABD'den gelen bağlantıları kabul etmez.
4. **İşletim sistemi:** kontrol paneli veya uygulama içermeyen düz **Ubuntu 24.04** (Plain OS). 22.04 da çalışır.
5. **Root parolası:** güçlü bir parola belirleyin ve parola yöneticinizde saklayın. Günlük işte gerekmez (SSH anahtarı kullanacağız), ama acil durumda hPanel'deki tarayıcı terminali için lazım olabilir.
6. Ödemeyi yapın. Sunucu birkaç dakikada hazır olur ve hPanel'de VPS sayfasında **IP adresi** görünür.

Hesabı açmak ve ödemek size aittir; bu adımları sizin yerinize kimse yapamaz.

## 3. Bilgisayarınızda SSH anahtarı oluşturmak

SSH anahtarı, sunucuya parola yerine kullanılan bir dosya çiftidir: **özel anahtar** bilgisayarınızda kalır (kimseyle paylaşılmaz), **açık anahtar** (`.pub`) sunucuya verilir.

Başlat menüsünde **PowerShell** açın ve yazın:

```powershell
ssh-keygen -t ed25519 -f "$HOME\.ssh\id_ed25519"
```

- "Enter passphrase" sorusunda bir anahtar parolası yazabilirsiniz (önerilir; her bağlantıda sorulur) ya da boş bırakıp Enter'a basabilirsiniz. Boş bırakırsanız `id_ed25519` dosyasını kimseyle paylaşmayın.
- `ssh-keygen` bulunamazsa: Ayarlar > Sistem > İsteğe bağlı özellikler > **OpenSSH İstemcisi**'ni ekleyin.
- Zaten bir anahtarınız varsa (dosya varsa) üzerine yazmayın; "Overwrite?" sorusuna `n` deyin ve mevcut anahtarı kullanın.

Açık anahtarı panoya kopyalayın:

```powershell
Get-Content "$HOME\.ssh\id_ed25519.pub" | Set-Clipboard
```

hPanel'de **VPS > (sunucunuz) > Ayarlar (Settings) > SSH anahtarları (SSH keys) > SSH anahtarı ekle** bölümüne yapıştırıp kaydedin. (Sunucuyu satın alırken kurulum sihirbazı da SSH anahtarı sorabilir; orada da aynı satırı yapıştırabilirsiniz.)

## 4. Sunucuya ilk bağlantı

```powershell
ssh root@SUNUCU_IP
```

İlk bağlantıda "Are you sure you want to continue connecting (yes/no)?" sorusu çıkar: `yes` yazıp Enter'a basın. `root@...:~#` ile başlayan bir satır görürseniz sunucudasınız. Çıkmak için `exit`.

## 5. Kurulum betiği (install.sh)

Bilgisayarınızda, proje klasöründe PowerShell açıp kurulum betiğini sunucuya kopyalayın ve bağlanın:

```powershell
cd C:\Users\Dell\Desktop\trading-agent
scp .\deploy\install.sh root@SUNUCU_IP:/root/install.sh
ssh root@SUNUCU_IP
```

Sunucuda (artık `root@...#` satırındasınız):

```bash
bash /root/install.sh
```

Betik şunları yapar (birkaç dakika sürer; tekrar tekrar çalıştırmak güvenlidir):

- Saat dilimini İstanbul yapar ve **saat eşitlemeyi** (chrony) açar. Binance, saati kayık sunucudan gelen istekleri reddeder.
- Python 3.14, git ve gerekli paketleri kurar.
- Ajan için ayrı ve yetkisiz bir **tradeagent** kullanıcısı açar; her şey `/opt/tradeagent` altında durur.
- Kodu GitHub'dan indirir (sonraki adım), sanal ortamı kurar.
- İki servis kurar: **tradeagent-watch** (7/24 izleme) ve **tradeagent-panel** (panel). Sunucu açılınca kendiliğinden başlarlar, çökerlerse 15 saniye sonra yeniden başlarlar.
- **Güvenlik duvarını** açar: dışarıdan yalnızca SSH'a izin verir. Panel internete hiç açılmaz.
- Otomatik **güvenlik güncellemelerini** ve günlük **yedeklemeyi** açar.

## 6. GitHub deploy key

Depo özel (private) olduğu için sunucunun onu indirmesine izin vermeniz gerekir. İlk çalıştırmada betik durur ve `ssh-ed25519 AAAA...` ile başlayan **tek satırlık bir anahtar** yazdırır:

1. Tarayıcıda GitHub'da deponuzu açın: **Settings > Deploy keys > Add deploy key**.
2. **Title:** `hostinger-vps`
3. **Key:** sunucunun yazdırdığı satırın tamamını yapıştırın.
4. **Allow write access** kutusunu **işaretlemeyin** (sunucu yalnızca okur).
5. **Add key** deyin ve sunucuda betiği yeniden çalıştırın: `bash /root/install.sh`

Bu anahtar yalnızca bu depoyu okuyabilir; ne parolanızdır ne de bir API anahtarı. Bu kez kurulum sonuna kadar gider ve şu uyarıyla biter:

```
Kurulum tamam, ama servisler BAŞLATILMADI: eksik dosya: config.yaml .env
```

Bu beklenen durumdur: API anahtarlarınız GitHub'da yoktur, onları 8. adımda bilgisayarınızdan yükleyeceksiniz. `exit` ile sunucudan çıkın.

## 7. Bilgisayardaki izlemeyi kapatmak

Bilgisayar ve sunucu **aynı anda çalışmamalı**: ikisi de aynı hesapta işlem açar ve aynı fırsata iki kez girilebilir. Ayrıca bir Telegram botunu aynı anda yalnızca tek bir makine dinleyebilir (onay butonları); ikisi birden çalışırsa mesajlar karışır.

Bilgisayarda, proje klasöründe:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\Disable-LocalWatch.ps1
```

Bu, Görev Zamanlayıcı'daki `tradeagent-watch` görevini durdurur ve kapatır (silmez; geri açmak için `-Enable`). Açık bir yerel panel penceresi varsa onu da kapatın.

Bilgisayarın Telegram botunu bir daha dinlememesi için (ör. elle bir `watch` başlatırsanız ya da görev yeniden açılırsa) bilgisayardaki `.env` dosyasına şu satırı da ekleyin:

```
TELEGRAM_POLLER=false
```

Bu satır sunucuya kopyalansa da sunucu botu dinlemeye devam eder (servis dosyası `TELEGRAM_POLLER=true` der). Bot yine de iki yerde dinlenirse Telegram'a `⚠ DİKKAT: bu bot iki yerde dinleniyor` mesajı gelir; `/durum` cevabının sonundaki `Yanıtlayan:` satırı hangi makinenin cevap verdiğini gösterir. Ayrıntılar: [docs/TELEGRAM.md](TELEGRAM.md), 7. adım.

## 8. Ayarları ve işlem geçmişini sunucuya taşımak

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\Send-ToServer.ps1 -Server SUNUCU_IP
```

Betik şunları yükler: `config.yaml`, `.env` (API anahtarları, Telegram) ve `data\` klasöründeki işlem geçmişi (`journal.sqlite`) ile durum dosyaları (god mode, paper hesap, panel bildirimleri, Telegram düğmelerinin durumu). Durum dosyaları hep birlikte gider: sunucuda önceden kalan eski bir god mode veya Telegram durumu yeni journal'ın yanında kalmaz. Dosyalar GitHub'a hiç gitmez; şifreli SSH bağlantısıyla doğrudan sunucuya kopyalanır. Sunucuda sahibi `tradeagent` kullanıcısı olur ve yalnızca o okuyabilir (izin 600). Son olarak servisler başlar ve durumları ekrana yazılır: iki serviste de `active (running)` görmelisiniz. Bir servis çalışmıyorsa betik son kayıt satırlarını yazar ve hata ile biter.

`config.yaml` içinde `data_dir: data` satırı olmalıdır (`config.example.yaml`'daki gibi): sunucudaki servis yalnızca uygulama klasöründeki `data/` klasörüne yazabilir. Satır yoksa betik yüklemeyi reddeder.

Bundan sonra işlem geçmişinin asıl kopyası **sunucudadır**; bilgisayardaki `data\` klasörü eski bir kopya olarak kalır.

- Sonradan yalnızca `config.yaml` veya `.env` değiştirirseniz: `-NoData` ekleyin. Betik zaten sunucudaki journal'ın üzerine kendiliğinden yazmaz; bilerek değiştirmek isterseniz `-ReplaceData`.
- Betik, bilgisayardaki izleme görevi hâlâ açıksa yüklemeyi reddeder (7. adım).

## 9. Binance API anahtarına sunucu IP'si

Kurulumun sonunda sunucunun IP adresi yazılır (hPanel'deki adresle aynıdır). Binance API anahtarınızda **IP kısıtlaması** açıksa (önerilir) bu adresi listeye ekleyin; yoksa Binance sunucudan gelen istekleri reddeder.

- Demo hesap: <https://demo.binance.com/en/my/settings/api-management>
- Gerçek hesap: Binance > API Yönetimi > anahtarınız > **Edit restrictions** > "Restrict access to trusted IPs only" > sunucu IP'sini ekleyin.
- Para çekme (Withdrawals) yetkisi her zaman **kapalı** kalsın.

Bağlantıyı sunucuda deneyin (anahtar değerleri ekrana yazılmaz):

```bash
ssh root@SUNUCU_IP
cd /opt/tradeagent/app
sudo -u tradeagent /opt/tradeagent/venv/bin/tradeagent --config /opt/tradeagent/app/config.yaml check --live
```

`Hesap bağlantısı : OK - ...` ve `Saat : Binance ile uyumlu` görmelisiniz. (Sunucudaki saat uyarısı "Windows saatini düzeltin" der; sunucuda bunun karşılığı 18. adımdaki saat satırıdır.)

## 10. Kayıtları izlemek

Ajanın çıktısı (bilgisayardaki `data\watch.log` yerine) sunucunun kayıt sistemine gider. Sunucuya bağlanıp:

```bash
journalctl -u tradeagent-watch -f          # canlı izle (çıkmak: Ctrl+C)
journalctl -u tradeagent-watch -n 100      # son 100 satır
journalctl -u tradeagent-watch --since "1 hour ago"
journalctl -u tradeagent-panel -f          # panelin kayıtları
systemctl status tradeagent-watch tradeagent-panel
```

Telegram bildirimleri eskisi gibi gelir; günlük kullanımda sunucuya bağlanmanız gerekmez.

## 11. Paneli açmak

Panel sunucuda yalnızca sunucunun kendi içinden (127.0.0.1:8765) erişilebilir; internete açık değildir. Bilgisayarınızdan şifreli bir **SSH tüneli** ile açılır:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\Open-ServerPanel.ps1 -Server SUNUCU_IP
```

Tarayıcıda `http://127.0.0.1:8765` açılır ve **sunucudaki** paneli gösterir: onaylar, pozisyonlar, god mode, acil durdurma, hepsi sunucudaki ajana gider. Panel açık kaldıkça PowerShell penceresini kapatmayın; işiniz bitince pencerede **Ctrl+C**. Ajan sunucuda çalışmaya devam eder.

Bilgisayarda yerel panel açıksa 8765 portu dolu olur ve betik uyarır: önce yerel paneli kapatın.

## 12. Güncelleme

Yeni kod GitHub'a (main dalına) gönderildikten sonra sunucuda:

```bash
ssh root@SUNUCU_IP
bash /opt/tradeagent/app/deploy/update.sh
```

Betik kodu çeker, paketi yeniden kurar, servisleri yeniden başlatır ve durumu gösterir. Servislerden biri birkaç saniye sonra çalışmıyorsa son kayıt satırlarını yazar ve `HATA` ile biter. Yalnızca GitHub'daki kod sunucuya gelir: bilgisayarda yapılıp gönderilmemiş değişiklikler gelmez. Sistem ayarlarını da (Python sürümü, güvenlik duvarı) yenilemek isterseniz `bash /opt/tradeagent/app/deploy/install.sh` da güvenle yeniden çalıştırılabilir.

## 13. Yedekler

- İşlem geçmişi (journal) **her gün** otomatik yedeklenir: `/opt/tradeagent/backups/journal-YYYY-MM-DD_HHMMSS.sqlite`. Son **14 günün** yedekleri tutulur, daha eskiler silinir. Yedek, ajan çalışırken de tutarlı alınır.
- Elle yedek: `systemctl start tradeagent-backup` (sonuç: `journalctl -u tradeagent-backup -n 5`).
- Bir yedeği bilgisayara indirmek (PowerShell'de):

```powershell
scp root@SUNUCU_IP:/opt/tradeagent/backups/journal-2026-11-27_000000.sqlite .\
```

- hPanel'de VPS için **Snapshot** (anlık görüntü) ve haftalık yedekleme de vardır; büyük bir değişiklikten önce bir snapshot almak iyi bir alışkanlıktır.

## 14. Sunucu yeniden başlarsa

Bir şey yapmanız gerekmez: servisler sunucu açılınca kendiliğinden başlar (Hostinger bakımı, elektrik kesintisi, `reboot`). Ajan çökerse 15 saniye sonra yeniden başlatılır. Otomatik güvenlik güncellemeleri açıktır; bazı çekirdek güncellemeleri yeniden başlatma ister. Sunucuya bağlandığınızda "System restart required" yazıyorsa uygun bir zamanda `reboot` yazın; ajan bir iki dakika içinde kendiliğinden geri gelir.

## 15. İzleme komutunu değiştirmek

Sunucudaki izleme komutu:

```
watch --universe --tf 5m,15m --htf 1d --live --no-desktop
```

Bu **bildirim** modudur ve hem demo hem gerçek para hesabında çalışır: her fırsat Telegram'a gelir, emir Telegram'daki **Onayla** düğmesiyle ya da panelden onaylayınca gider. God mode panelden açıksa ajan onay beklemeden gönderir (demo ve gerçek para). Bilgisayardaki görevden farkı `--demo-auto` olmamasıdır: o bayrak gerçek para hesabında ajanın başlamasını engeller.

Değiştirmek için (ör. yalnızca belirli coinler) sunucuda ek ayar açın:

```bash
systemctl edit tradeagent-watch
```

Açılan düzenleyicide (nano), `### Anything between here and the comment below will become the contents of the drop-in file` satırının hemen altına şunu yazın (ikinci `ExecStart` satırı sizin komutunuzdur; ilk boş `ExecStart=` eskisini siler):

```ini
[Service]
ExecStart=
ExecStart=/opt/tradeagent/venv/bin/tradeagent --config /opt/tradeagent/app/config.yaml watch --symbols BTC/USDT:USDT,ETH/USDT:USDT --tf 15m --live --no-desktop
```

Kaydedip çıkın (Ctrl+O, Enter, Ctrl+X) ve `systemctl restart tradeagent-watch`. Bu ek ayar güncellemelerde silinmez. `deploy/systemd/tradeagent-watch.service` dosyasını doğrudan düzenlemeyin; `update.sh` onu her seferinde yeniler.

Demo hesapta her fırsatın onaysız gönderilmesini istiyorsanız komutun sonuna `--demo-auto` ekleyebilirsiniz. Gerçek para hesabına geçmeden önce `--demo-auto`'yu ek ayardan çıkarın (`systemctl edit tradeagent-watch`; ek ayarı tamamen silmek için `systemctl revert tradeagent-watch`): bu bayrak gerçek para hesabında ajanın başlamasını reddeder. Servis o zaman yeniden denemez, `systemctl status tradeagent-watch` içinde `failed` görünür ve kayıtta `OTOMATİK MOD REDDEDİLDİ` yazar. Onaysız işlem gerçek parada yalnızca panelden açılan god mode ile mümkündür.

## 16. Güvenlik

- **Panel portu asla internete açılmaz.** Güvenlik duvarı yalnızca SSH'a izin verir ve panel zaten yalnızca 127.0.0.1'i dinler. `ufw allow 8765` gibi bir komut çalıştırmayın; paneli her zaman tünelle açın (11. adım).
- **`.env` gizli kalır:** yalnızca bilgisayarınızda ve sunucuda durur, GitHub'a, sohbete veya ekran görüntüsüne girmez. Sunucuda yalnızca `tradeagent` kullanıcısı okuyabilir. Bir anahtar sızdıysa borsada hemen silip yenisini oluşturun ve `Send-ToServer.ps1 -NoData` ile yükleyin.
- **SSH yalnızca anahtarla:** anahtarla girişin çalıştığından emin olduktan sonra parola ile girişi kapatabilirsiniz (isteğe bağlı, sunucuda):

  ```bash
  printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n' > /etc/ssh/sshd_config.d/00-yalnizca-anahtar.conf
  systemctl reload ssh
  sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication)'
  ```

  Son komut iki satır yazmalı: `passwordauthentication no` ve `kbdinteractiveauthentication no`. Dosya adı `00-` ile başlar, çünkü SSH bir ayarın okuduğu **ilk** değerini kullanır ve bu klasördeki dosyaları ada göre sırayla okur; Ubuntu görüntülerindeki `50-cloud-init.conf` parola girişini açık tutar ve adı sonra gelen bir dosyayı geçersiz kılar. `yes` görürseniz `ls /etc/ssh/sshd_config.d/` ile daha önce okunan bir dosya arayın.

  Kapattıktan sonra **yeni bir PowerShell penceresinde** `ssh root@SUNUCU_IP` ile girebildiğinizi deneyin; açık pencereyi o zamana kadar kapatmayın. Anahtar dosyanızı kaybederseniz hPanel'deki tarayıcı terminali ve root parolası ile girersiniz.
- Hostinger hesabınızda iki adımlı doğrulamayı (2FA) açın: sunucunuza hPanel'den de erişilebilir.
- Binance anahtarı: para çekme kapalı, IP kısıtlaması açık ve yalnızca sunucu IP'si (9. adım).
- Deploy key yalnızca okuma yetkilidir; sunucu GitHub'daki kodu değiştiremez.

## 17. Maliyet

- **Hostinger KVM VPS:** en küçük plan aylık birkaç dolardır (uzun dönem peşin ödemede daha ucuzdur). Güncel fiyat ve yenileme fiyatı Hostinger'ın sayfasında yazar; yenileme fiyatı ilk dönem fiyatından yüksek olabilir.
- Başka ücret yoktur: GitHub özel depo, Telegram botu ve Binance Demo Trading ücretsizdir. Betikler ek ücretli bir hizmet kurmaz.

## 18. Sorun giderme ve bilgisayara geri dönmek

| Belirti | Ne yapmalı |
|---|---|
| Servis çalışmıyor | `journalctl -u tradeagent-watch -n 50` son hatayı gösterir. `systemctl status tradeagent-watch` içinde `Condition: start condition unmet` yazıyorsa `config.yaml` veya `.env` yüklenmemiştir (8. adım). |
| `failed` ve kayıtta `Ayar hatası` ya da `OTOMATİK MOD REDDEDİLDİ` | Ajan başlamayı reddetti; servis bu durumda yeniden denemez. `config.yaml`'ı düzeltip `Send-ToServer.ps1 -NoData` ile yükleyin. Gerçek para hesabında `--demo-auto` kullanılamaz (15. adım). |
| Binance "Invalid API-key, IP, or permissions" | Sunucu IP'si API anahtarının listesinde değil (9. adım). |
| Saat sorunu | `timedatectl` çıktısında `System clock synchronized: yes` olmalı; değilse `bash /root/install.sh` ile kurulumu yeniden çalıştırın. |
| Panel tüneli açılmıyor | Bilgisayarda yerel panel açık olabilir (8765 dolu); kapatın. Sunucuda `systemctl status tradeagent-panel`. |
| Telegram mesajları ikişer geliyor, onay butonları tepki vermiyor ya da "bu bot iki yerde dinleniyor" mesajı geliyor | Bilgisayardaki izleme hâlâ çalışıyor olabilir: `Disable-LocalWatch.ps1` ve bilgisayarın `.env` dosyasında `TELEGRAM_POLLER=false` (7. adım). |
| `Permission denied (publickey)` | SSH anahtarı hPanel'e eklenmemiş ya da farklı bir anahtar dosyası kullanılıyor: betiklere `-KeyPath` ile verin. |

**Bilgisayara geri dönmek** (sunucuyu bırakmak isterseniz):

1. Sunucuda servisleri kapatın: `ssh root@SUNUCU_IP systemctl disable --now tradeagent-watch tradeagent-panel`
2. Sunucudaki `data/` klasörünün **tamamını** bilgisayara alın (PowerShell, proje klasöründe). Bilgisayardaki eski kopya silinmez, `data-eski-...` adıyla kenara alınır:

   ```powershell
   Rename-Item .\data "data-eski-$(Get-Date -Format yyyyMMdd-HHmmss)"
   New-Item -ItemType Directory .\data | Out-Null
   scp "root@SUNUCU_IP:/opt/tradeagent/app/data/*" .\data\
   ```

   Yalnızca `journal.sqlite`'ı almayın: bilgisayarda kalan eski `god_mode.json`, god mode'u sunucuda kapattığınız hâliyle değil eski hâliyle (ör. açık ve eski kâr kilidi tabanıyla) geri getirir; eski Telegram durumu da düğme basışlarını karıştırır.
3. Yerel izlemeyi açın: `powershell -ExecutionPolicy Bypass -File .\scripts\Disable-LocalWatch.ps1 -Enable`

## Kit dosyaları

| Dosya | Görevi |
|---|---|
| `deploy/install.sh` | Sunucu kurulumu (root, tekrar çalıştırılabilir) |
| `deploy/update.sh` | Kodu güncelle, paketi kur, servisleri yeniden başlat |
| `deploy/backup.sh` | Günlük journal yedeği (14 gün) |
| `deploy/systemd/tradeagent-watch.service` | 7/24 izleme servisi |
| `deploy/systemd/tradeagent-panel.service` | Panel servisi (yalnızca 127.0.0.1:8765) |
| `deploy/systemd/tradeagent-backup.service`, `deploy/systemd/tradeagent-backup.timer` | Günlük yedek zamanlayıcısı |
| `scripts/Send-ToServer.ps1` | `config.yaml`, `.env` ve journal'ı sunucuya yükler |
| `scripts/Open-ServerPanel.ps1` | Sunucudaki paneli SSH tüneliyle açar |
| `scripts/Disable-LocalWatch.ps1` | Bilgisayardaki izleme görevini kapatır (`-Enable` ile açar) |
