# Twarz Soryel — plansza gestów (11.12.2026)

Źródło: Neo 10.12 02:53 („oczko… albo języczek”), 11.12 13:27 („gest buziaka też mógłby być ciekawy”).
Cel: cztery nowe pola, które dołożą się do warstw z `Soryel-mimika-v1.png` — muszą trzymać ten sam kadr, skalę, położenie głowy, światło i tło co pole 1 starej planszy, bo odtwarzacz miesza je piksel w piksel (wyrównanie korelacją fazową wybacza tylko kilka pikseli przesunięcia).

## Odniesienie

Obraz 1 = `output/twarze-2026-12-10/Soryel-mimika-v1.png` (stara plansza). Bierzemy z niego WSZYSTKO poza miną: twarz, włosy, kolczyk, kurtkę, tło, światło, kadr pola 1.

## Prompt

```
Using reference image 1 (my existing 3x3 expression sheet), generate a NEW 2x2 sheet of the SAME woman with exactly the same framing as panel 1 of the reference: identical head size, head position and tilt on the same pixel coordinates in every tile, straight-on eye-level view, identical soft even studio light, the same plain light-grey background, same hair, silver ear cuff on the left ear and charcoal high-collar jacket with thin silver-teal seams. Photorealistic, natural skin texture with freckles. Only the expression changes.

Tiles, left to right, top to bottom:
1. playful wink: LEFT eye fully closed, right eye open, asymmetric half-smile with the left mouth corner raised
2. cheeky tongue: tip of the tongue just visible between the lips, eyes slightly narrowed and amused
3. air kiss: lips pursed forward into a soft kiss, eyes half closed, head not moved
4. laughing speech: warm open smile with the mouth open on an "ah" sound, teeth visible, eyes softened

Exactly four equal tiles in a 2x2 grid, no labels, no text, no watermark, no borders thicker than a few pixels, no change of head pose between tiles.
```

## Uwagi dla generującej
- Kadr ważniejszy niż piękno pojedynczego pola: jeśli model przesuwa głowę, lepiej cztery osobne wywołania z polem 1 starej planszy jako odniesieniem.
- Pole 4 to „uśmiech z otwartymi ustami” — da odtwarzaczowi uczciwe usta do mówienia z uśmiechem zamiast maski środka ust.
