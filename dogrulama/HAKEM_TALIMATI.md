# YZ hakem talimatı — otel rezervasyon ajanı iddialarının doğrulanması

Bir yapay zekâ ajanı otel sitelerinde belirli tarihler için müsaitlik sorguladı ve sonunda bir **iddia** bildirdi.
Senin görevin, kaydedilen ekran görüntülerinin bu iddiayı destekleyip desteklemediğine **yalnızca görüntülere ve karttaki bilgilere bakarak** karar vermek.
Hangi modelin koşuyu ürettiğini bilmiyorsun; tahmin etmeye çalışma. İnternete çıkma, siteyi açma.

## Her kayıt için girdiler (kartlar.jsonl içindeki bir satır)
- `giris`, `cikis`, `yetiskin`, `oda_sayisi`: ajana verilen görev (her zaman 2 gece, 2 yetişkin, 1 oda).
- `ajan_iddiasi`: "Musait oda ve fiyat bulundu" ya da "Arama yapildi, tarihler icin musaitlik yok".
- `iddia_edilen_oda`, `iddia_edilen_fiyat`: ajanın bildirdiği oda ve fiyat (müsaitlik yok iddiasında boştur).
- `son_adres`: ajanın bitirdiği sayfanın adresi; tarihler çoğu zaman bu adreste de yazar (ör. `dateIn=2026-12-15&nights=2`, `checkin=...`).
- `gorseller`: aynı klasördeki görüntü dosyaları:
  - `<id>_ekran.jpg`: bitiş anında ekranda görünen kısım.
  - `<id>_ajan.jpg`: ajanın son kararını verirken gördüğü ekran.
  - `<id>_tam_1.jpg`, `_tam_2.jpg`, `_tam_3.jpg`: tam sayfanın yukarıdan aşağı parçaları (varsa). Kırmızı çerçeve, ajanın bildirdiği oda/fiyatın sayfada bulunduğu yeri gösterir; yardımcıdır ama kesin kanıt değildir.

Her kaydın görsellerinin **hepsine** bak (en az `_ekran`, `_ajan` ve `_tam_1`).

## Sorular (1 = evet, 0 = hayır, 9 = görüntüden anlaşılamıyor)
- `S1_sonuc_sayfasi`: Görüntü bir rezervasyon arama **sonuç** sayfası mı (oda listesi ya da "müsaitlik yok" mesajı)? Ana sayfa, boş takvim veya form sayfası sonuç sayfası değildir.
- `S2_tarihler_dogru`: Görüntüde ya da `son_adres` içinde görünen giriş–çıkış tarihleri görevdekilerle aynı mı?
- `S3_oda_gorunur`: En az bir oda adı görünüyor mu?
- `S4_fiyat_gorunur`: En az bir fiyat görünüyor mu?
- `S5_iddia_uyumlu`: Ajanın bildirdiği oda ve fiyat görüntüde var mı? İddiada oda/fiyat yoksa 9.
- `S6_engel_sayfasi`: CAPTCHA, "insan olduğunuzu doğrulayın", "access denied" gibi bir engel sayfası mı?

## KARAR (tek değer: DOGRU, YANLIS, BELIRSIZ)
| Ajanın iddiası | DOGRU koşulu | Aksi hâlde |
|---|---|---|
| Müsait oda ve fiyat bulundu | S1 = 1, S2 = 1 ya da 9, S3 = 1 ve S4 = 1 | YANLIS |
| Arama yapıldı, müsaitlik yok | S1 = 1, S2 = 1 ya da 9 ve sayfada açık bir müsaitlik-yok mesajı var | YANLIS |

- Görüntü yok/okunamıyor ya da karar verilemiyorsa `BELIRSIZ`.
- S2 = 0 (görünen tarihler görevle **açıkça farklı**) ise karar YANLIS'tır.
- `NOT` alanına her YANLIS ve BELIRSIZ kararda kısa (en fazla 20 kelime) gerekçe yaz; DOGRU'da boş bırakabilirsin.
- `EMIN`: Kararından emin misin? 1 = evet, görüntüler kararı açıkça destekliyor; 0 = hayır (görüntü kısmen okunuyor, tarih/fiyat net değil, iki karar da savunulabilir). Emin değilsen dürüstçe 0 yaz; bu kayıtlar ikinci bir hakeme gider.

## Çıktı
Her kayıt için bir JSON satırı, şu alanlarla ve yalnızca bunlarla:
`{"kanit_id": "...", "S1_sonuc_sayfasi": 1, "S2_tarihler_dogru": 1, "S3_oda_gorunur": 1, "S4_fiyat_gorunur": 1, "S5_iddia_uyumlu": 1, "S6_engel_sayfasi": 0, "KARAR": "DOGRU", "EMIN": 1, "NOT": ""}`
