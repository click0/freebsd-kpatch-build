# freebsd-kpatch-build

Збирає **live-патчі для ядра FreeBSD зі звичайних diff вихідного коду**.
Це аналог [`kpatch-build`](https://github.com/dynup/kpatch) / `klp-build`
з Linux.

> **Автор ідеї та підсистеми ядра — Federico Angelilli.** Ядерна частина
> (підсистема live patching, `buildpatch(8)`, `buildpatch.mk`) — його робота
> в межах [FreeBSD Google Summer of Code 2026](https://wiki.freebsd.org/SummerOfCode2026Projects): Phabricator
> [D59491](https://reviews.freebsd.org/D59491), гілка
> [`fedang/freebsd-src@gsoc-livepatch`](https://github.com/fedang/freebsd-src/tree/gsoc-livepatch).
> Цей репозиторій — незалежний супутній інструмент. Він автоматизує крок,
> який у його підсистемі робиться вручну: написання модуля-патча. Проєкт не
> пов'язаний ні з FreeBSD Project, ні з dynup/kpatch, ні з автором ядерної
> частини.

[English](README.md) · [Аналіз коду ядра](docs/ANALYSIS.md) ·
[План робіт](TODO.md) · [Відстеження upstream](docs/UPSTREAM.md)

## Стан

**Експериментальний.** Ядерна частина ще в розробці й до FreeBSD не влита.
Перед завантаженням патча на машину, яка вам важлива, прочитайте
[docs/ANALYSIS.md](docs/ANALYSIS.md). Інструмент перевірено на синтетичному
образі ядра та зі справжнім `buildpatch(8)` з гілки автора. 5 грудня 2026 року
один невеликий патч пройшов повний цикл на справжньому ядрі з гілки автора
в QEMU: збирання, завантаження, увімкнення, вимкнення, вивантаження
([docs/UPSTREAM.md](docs/UPSTREAM.md)); щоб ядро з вершини гілки взагалі
завантажилося, знадобилося локальне виправлення (B10 у docs/ANALYSIS.md).
Працює лише на amd64, бо ядерна частина підтримує тільки amd64.

## Як працює

1. Накладає патч на `/usr/src`.
2. Запускає `make -n` у каталозі збирання ядра і дізнається, які об'єкти
   перезбираються і якою командою.
3. Компілює кожен з них двічі (з патчем і без) тією ж командою плюс
   `-ffunction-sections -fdata-sections`.
4. Порівнює об'єкти по функціях: код і нормалізовані релокації, тобто
   посилання за змістом, а не за зсувом.
5. Копіює змінені та нові функції в новий об'єкт. Посилання на незмінений
   код і дані ядра стають невизначеними символами: глобальні розв'язує
   лінкер kld, статичні — запис `PATCH_RELOC` з точною позицією символу.
6. Генерує метадані й збирає `.ko` через `buildpatch.mk` і `buildpatch(8)`.

Після цього дерево повертається до початкового стану разом із часовими
мітками файлів.

Перевірки:

* GNU build-id ядра вшивається в патч; `--check-running` додатково звіряє
  його з `sysctl kern.build_id`;
* компілятор має бути той самий, що записаний у `.comment` образу
  `kernel.full`;
* кожна цільова функція має бути в `kernel.full`, бути довшою за 5 байтів
  і починатися з `push %rbp`;
* `sympos` рахується за правилами **ядра** й передається явно. Це обходить
  розбіжність в upstream `buildpatch`, через яку може бути вибрано не той
  символ (пункт C1 в аналізі);
* зміни, які live-патч не може виразити, відхиляються: статичні дані,
  linker sets (SYSINIT/SYSCTL/MODULE/DPCPU/VNET), асемблер.

## Вимоги

* дерево `/usr/src` **на тому самому коміті, що й запущене ядро**, з
  накладеною гілкою live patching;
* каталог збирання цього ядра (`kernel.full` і `.o`). Зберігайте його для
  кожного ядра, яке розгортаєте;
* `python3` 3.6+ (лише стандартна бібліотека), `patch(1)`, `make(1)`.

Для ядер, які плануєте патчити наживо, рекомендовано:

```
makeoptions	CONF_CFLAGS="-mllvm -enable-shrink-wrap=false"
```

## Використання

```sh
cd /usr/src
make buildenv BUILDENV_SHELL="/opt/freebsd-kpatch-build/kpatch-build build \
    -s /usr/src -d /usr/obj/usr/src/amd64.amd64/sys/GENERIC \
    -n fix_foo -O /root/patches /root/fix-foo.patch"

kldload /root/patches/fix_foo.ko
sysctl kern.patch.fix_foo.enable=1
sysctl kern.patch.trampolines

sysctl kern.patch.fix_foo.enable=0     # відкат
kldunload fix_foo
```

Повний список опцій наведено в [README.md](README.md#usage).

## Тести

```sh
python3 -m unittest discover -s tests -v
```

Потрібні `clang` і `ld.lld`. Для тесту сумісності зі справжнім `buildpatch`
потрібні мережа та заголовки libelf.

Перевірка на справжньому ядрі без FreeBSD-машини (хмарна сесія Ubuntu,
крос-збирання + QEMU): [docs/CLOUD-TEST.md](docs/CLOUD-TEST.md), скрипт
підготовки `tools/cloud-setup.sh`. Після першого налаштування
`tools/vmtest/run-cycle.sh` перезбирає ядро й патч і проганяє перевірки
у віртуальній машині приблизно за 4 хвилини.

## Автор і ліцензія

* Автор: Vladyslav V. Prodan
* Контакт: github.com/click0
* Ідея та підсистема live patching ядра: **Federico Angelilli**
  ([проєкт FreeBSD GSoC 2026 «Live-patching for the FreeBSD kernel»](https://wiki.freebsd.org/SummerOfCode2026Projects),
  Phabricator [D59491](https://reviews.freebsd.org/D59491))
* Версія: 0.1.0
* Ліцензія: BSD 3-Clause "New" or "Revised" License ([LICENSE](LICENSE))
* Рік: 2026
