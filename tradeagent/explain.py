"""Plain-language explanation of a ticket for someone new to charts.

Built only from the setup's measured levels (no guesses): the daily direction,
the liquidity sweep, the break of structure (MSS), the fair value gap (FVG)
used for the entry, why the stop and the target sit where they do, the
reward-to-risk and what can go wrong.
"""

from typing import Any

from tradeagent.analog import percent_of
from tradeagent.exits import PartialPlan
from tradeagent.models import OrderTicket, Setup
from tradeagent.notify import num
from tradeagent.risk import rr_after_fees

ANALOG_TITLE = "Geçmişte benzer mumlar"
ANALOG_CAVEAT = (
    "Geçmişte işe yarayan bir yapı gelecekte de işe yarayacak diye bir garanti yok; "
    "benzer örnekler birbirine bağımlı olabilir."
)

_LEVEL_TR = {
    "swing_low": "önceki dip",
    "swing_high": "önceki tepe",
    "PDL": "dünün en düşük fiyatı",
    "PDH": "dünün en yüksek fiyatı",
    "EQL": "birbirine eşit iki dip",
    "EQH": "birbirine eşit iki tepe",
}


def tr(value: float | None) -> str:
    """Turkish number: 60.097,5 (dot for thousands, comma for decimals)."""
    if value is None:
        return "-"
    return num(float(f"{float(value):.8g}")).replace(",", "\0").replace(".", ",").replace("\0", ".")


def _reward_lines(ticket: OrderTicket) -> list[tuple[str, str]]:
    target = ticket.take_profit
    if ticket.stop is None or target is None:
        return []
    try:
        ratio = rr_after_fees(ticket.entry, ticket.stop, target, ticket.fee_rate)
    except ValueError:
        return []
    break_even = 100.0 / (1.0 + ratio) if ratio > 0 else 100.0
    return [(
        "Kazanç / risk",
        f"Hedefe ulaşılırsa kazanç, stop olursa kaybın yaklaşık {tr(round(ratio, 2))} katı ({tr(round(ratio, 2))}R; "
        f"R = bu işlemde riske edilen tutar). Uzun vadede başabaş için bu tür işlemlerin yaklaşık "
        f"%{tr(round(break_even))}'ini kazanmak yeterli.",
    )]


def _risks() -> tuple[str, str]:
    return (
        "Ne ters gidebilir?",
        "Fiyat girişe hiç gelmeyebilir (emir 2 saat sonra ya da fiyat önce hedefe giderse iptal edilir) veya giriş "
        "dolduktan sonra stop'a gidebilir; o zaman zarar yukarıdaki risk tutarıyla sınırlı kalır. Bu bir olasılık "
        "oyunudur: tek bir işlemin sonucu garanti değildir, sonuç ancak çok sayıda işlemde ortaya çıkar.",
    )


def _staged_lines(ticket: OrderTicket, partial: PartialPlan | None) -> list[tuple[str, str]]:
    if partial is None:
        return []
    long = ticket.side.value == "long"
    rest = 100.0 - partial.pct
    text = (
        f"Hedefe tek seferde gidilmez, adım adım gidilir. Fiyat {tr(partial.tp1_price)} seviyesine "
        f"{'çıkınca' if long else 'inince'} (riske edilen mesafenin {tr(partial.r)} katı kadar lehe gidince, "
        f"{tr(partial.r)}R) pozisyonun %{tr(partial.pct)} kadarı kârla kapanır; kalan %{tr(rest)} hedef "
        f"{tr(ticket.take_profit)} seviyesine kadar devam eder."
    )
    if partial.move_stop:
        text += (
            f" Bu ilk kâr alınınca stop giriş fiyatına ({tr(round(partial.breakeven_price, 8))}, komisyon dahil) "
            "çekilir: kalan kısım artık zarar etmez. Böylece kârın bir kısmı erkenden cebe girer, geri kalanı "
            "risksiz koşar; fiyat sonra geri dönse bile işlem kârla ya da başabaş biter."
        )
    else:
        text += " Böylece kârın bir kısmı erkenden cebe girer; stop ise yerinde kalır (ayar gereği)."
    return [("Kademeli kâr alma", text)]


def percent_in(value: float) -> str:
    """``%90'ında``: a rounded percentage with the Turkish locative ending."""
    possessive = percent_of(value)
    return possessive + ("nda" if possessive[-1] in "ıu" else "nde")


def _share(value: Any) -> float:
    return float(value or 0.0) * 100.0


def _analog_lines(ticket: OrderTicket, summary: dict[str, Any] | None) -> list[tuple[str, str]]:
    """What the look-alike search found, for an ICT ticket (confirmation) or an analog ticket (its reason)."""
    if not summary:
        return []
    timeframe = summary.get("timeframe") or ticket.timeframe
    if summary.get("status") != "ok":
        if summary.get("status") == "no_data":
            return [(ANALOG_TITLE, (
                f"Bu sembolün {timeframe} grafiği için geçmiş veri yok; benzer mum karşılaştırması yapılamadı ve bilet "
                f"bu yüzden elenmedi. İndirmek için: tradeagent history --symbols {ticket.symbol} --tf {timeframe}"
            ))]
        return [(ANALOG_TITLE, "Benzer mum karşılaştırması bu sefer yapılamadı; bilet bu yüzden elenmedi.")]
    long = ticket.side.value == "long"
    count, hit = summary.get("count"), _share(summary.get("hit_rate"))
    text = (
        f"Grafikteki son {summary.get('k')} kapanmış mumun şekli (her mumun açılış, en yüksek, en düşük ve kapanış fiyatı, "
        f"oynaklığa göre ölçeklenmiş) bu sembolün {timeframe} grafiğindeki son {tr(summary.get('bars'))} mumluk "
        f"geçmişinde arandı ve en çok benzeyen {count} örnek bulundu. Bu benzerlerden sonraki {summary.get('horizon')} "
        f"mumda fiyat benzerlerin {percent_of(_share(summary.get('up_share')))} yükseldi, "
        f"{percent_of(_share(summary.get('down_share')))} düştü. "
    )
    if summary.get("kind") == "strategy":
        text += (
            f"Bu yüzden {'alış' if long else 'satış'} yönü seçildi. Aynı stop ve hedefle benzerlerin {percent_of(hit)} "
            f"stoptan önce hedefe ulaştı; ortalama sonuç {_signed(summary.get('expectancy_r'))}R. "
        )
    else:
        need = _share(summary.get("break_even"))
        verdict = "Geçmiş bu işlemi destekliyor." if hit >= need else (
            "Geçmiş bu işlemi desteklemiyor; ayar gereği yalnızca bilgi olarak gösteriliyor."
        )
        text += (
            f"Bu biletin kendi stop ve hedef mesafesiyle benzerlerin {percent_of(hit)} stoptan önce hedefe ulaştı "
            f"(bu kazanç/risk oranıyla başabaş için yaklaşık %{need:.0f} yeterli). {verdict} "
        )
    return [(ANALOG_TITLE, text + ANALOG_CAVEAT)]


def _signed(value: Any) -> str:
    number = round(float(value or 0.0), 2)
    return ("+" if number >= 0 else "") + tr(number)


def _analog_ticket_lines(ticket: OrderTicket, summary: dict[str, Any], action: str) -> list[tuple[str, str]]:
    long = ticket.side.value == "long"
    lines = [
        ("Önerilen işlem", f"{ticket.symbol} için {action}. Giriş {tr(ticket.entry)} (son kapanış fiyatı, limit emir), "
                           f"stop {tr(ticket.stop)}, hedef {tr(ticket.take_profit)} ({ticket.timeframe} grafik)."),
        *_analog_lines(ticket, summary),
        ("Stop neden orada?", (
            f"Stop {tr(ticket.stop)}: kârla biten benzer örneklerin {percent_in(float(summary.get('stop_percentile') or 90))} "
            f"fiyat bundan daha fazla ters gitmedi; stop'u bunun biraz dışına koyduk ki 'önce düşürüp stop patlatma' "
            f"iğnelerinde çıkmayalım. Fiyat buraya {'inerse' if long else 'çıkarsa'} fikir yanlış çıkmış demektir; zarar "
            "baştan belirlenen tutarda kalır."
        )),
        ("Hedef neden orada?", (
            f"Hedef {tr(ticket.take_profit)}: kârla biten benzerlerin tipik (ortanca) lehe hareketi. Uzak bir hedef yerine "
            "benzerlerin çoğunun ulaştığı küçük bir hedef seçildi."
        )),
    ]
    if ticket.trail_pct is not None and ticket.trail_activation is not None:
        lines.append(("İz süren stop", (
            f"Fiyat {tr(ticket.trail_activation)} seviyesine {'çıkınca' if long else 'inince'} iz süren stop devreye "
            f"girer: fiyat ulaştığı en iyi noktadan %{tr(ticket.trail_pct)} geri dönerse pozisyon kapanır, böylece "
            "kazancın bir kısmı korunur (sabit stop da yerinde kalır)."
        )))
    return [*lines, *_reward_lines(ticket), _risks()]


def explain(
    ticket: OrderTicket, setup: Setup | None, partial: PartialPlan | None = None, analog: dict[str, Any] | None = None
) -> list[tuple[str, str]]:
    """(başlık, açıklama) satırları, yeni başlayan biri için. ``partial``: kademeli kâr planı (varsa);
    ``analog``: benzer mum özeti (verilmezse biletin kendi özeti)."""
    long = ticket.side.value == "long"
    action = "alış (long: fiyatın yükselmesinden kazanç)" if long else "açığa satış (short: fiyatın düşmesinden kazanç)"
    summary = analog if analog is not None else ticket.analog
    if setup is None and summary and summary.get("kind") == "strategy" and summary.get("status") == "ok":
        return _analog_ticket_lines(ticket, summary, action)
    if setup is None:
        return [
            ("Bu işlem", f"Elle oluşturulan bir {action} işlemi; {tr(ticket.entry)} fiyatından giriş."),
            ("Stop", f"Fiyat {tr(ticket.stop)} seviyesine {'inerse' if long else 'çıkarsa'} pozisyon zararla kapanır; "
                     "zarar bu noktada sınırlanır."),
            ("Hedef", f"Fiyat {tr(ticket.take_profit)} seviyesine {'çıkarsa' if long else 'inerse'} pozisyon kârla kapanır."),
            *_staged_lines(ticket, partial),
            *_reward_lines(ticket),
            _risks(),
        ]
    up = setup.bias == "bullish"
    sweep_name = _LEVEL_TR.get(setup.sweep_kind, setup.sweep_kind)
    target_name = _LEVEL_TR.get(setup.target_kinds[0], setup.target_kinds[0]) if setup.target_kinds else "seviye"
    lines = [
        ("Önerilen işlem", f"{ticket.symbol} için {action}. Giriş {tr(ticket.entry)}, stop {tr(ticket.stop)}, "
                           f"hedef {tr(ticket.take_profit)} ({setup.timeframe} grafik)."),
        ("1. Genel yön", (
            "Günlük grafikte fiyat yukarı yönlü: dün, önceki günün tepesinin üstünde kapandı (ya da önceki günün "
            "dibini kısa süre kırıp geri döndü). Bu yüzden yalnızca alış fırsatı aranıyor."
            if up else
            "Günlük grafikte fiyat aşağı yönlü: dün, önceki günün dibinin altında kapandı (ya da önceki günün "
            "tepesini kısa süre aşıp geri döndü). Bu yüzden yalnızca satış fırsatı aranıyor."
        )),
        ("2. Tuzak: likidite süpürmesi", (
            f"Fiyat {tr(setup.sweep_level)} seviyesindeki {sweep_name} {'altına' if long else 'üstüne'} kısa süre "
            f"{'indi' if long else 'çıktı'} ({tr(setup.sweep_extreme)}'e kadar) ve hemen geri döndü. Bu seviyenin "
            f"{'altında' if long else 'üstünde'} çok sayıda stop emri birikir; fiyat onları tetikleyip ('likiditeyi alıp') "
            f"ters yöne dönebilir. Kısa süreli bu {'düşüş' if long else 'yükseliş'} çoğu zaman bir tuzaktır."
        )),
        ("3. Yön değişimi onayı (MSS)", (
            f"Ardından güçlü bir mum, son {'tepe' if long else 'dip'} olan {tr(setup.mss_level)} seviyesini "
            f"{'yukarı' if long else 'aşağı'} kırdı. Bu, {'satıcıların' if long else 'alıcıların'} gücünü kaybettiğine ve "
            f"{'alıcıların' if long else 'satıcıların'} kontrolü aldığına dair bir işarettir."
        )),
        ("4. Neden bu fiyattan giriş? (FVG)", (
            f"Bu hızlı hareket, {tr(setup.fvg_bottom)} ile {tr(setup.fvg_top)} arasında fiyatın neredeyse hiç işlem "
            "görmeden geçtiği bir boşluk bıraktı (FVG: adil değer boşluğu). Fiyat çoğu zaman bu boşluğa geri döner; "
            f"giriş, geri dönüşte boşluğun ortası olan {tr(ticket.entry)}'den yapılır. Böylece "
            f"{'yükselişin peşinden pahalıdan alınmaz' if long else 'düşüşün peşinden ucuzdan satılmaz'}; giriş, son hareketin "
            f"{'ucuz (alt)' if long else 'pahalı (üst)'} yarısında kalır."
        )),
        ("5. Stop neden orada?", (
            f"Stop {tr(ticket.stop)}: süpürülen {'dibin' if long else 'tepenin'} ({tr(setup.sweep_extreme)}) biraz "
            f"{'altında' if long else 'üstünde'}. Fiyat oraya {'inerse' if long else 'çıkarsa'} tuzak fikri yanlış çıkmış "
            "demektir; pozisyon kapanır ve zarar baştan belirlenen tutarda kalır."
        )),
        ("6. Hedef neden orada?", (
            f"Hedef {tr(ticket.take_profit)}: {'yukarıdaki' if long else 'aşağıdaki'} ilk dokunulmamış {target_name}. "
            f"Bu seviyede bekleyen emirler fiyatı kendine çeker ve fiyat orada çoğu zaman tepki verir; kâr orada alınır."
        )),
        *_analog_lines(ticket, summary),
        *_staged_lines(ticket, partial),
        *_reward_lines(ticket),
        _risks(),
    ]
    return lines
