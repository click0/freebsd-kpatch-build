# freebsd-kpatch-build

Збирає **live-патчі для ядра FreeBSD зі звичайних diff вихідного коду**.
Це аналог [`kpatch-build`](https://github.com/dynup/kpatch) / `klp-build`
з Linux.

> **Автор ідеї та підсистеми ядра — Federico Angelilli.** Live patching
> ядра FreeBSD (підсистема live patching, `buildpatch(8)`, `buildpatch.mk`) —
> його робота в межах [FreeBSD Google Summer of Code 2026](https://wiki.freebsd.org/SummerOfCode2026Projects): Phabricator
> [D59491](https://reviews.freebsd.org/D59491), гілка
> [`fedang/freebsd-src@gsoc-livepatch`](https://github.com/fedang/freebsd-src/tree/gsoc-livepatch).
> Цей репозиторій — незалежний супутній проєкт: інструмент, що пише
> модуль-патч із diff, і `kernel/` — незалежна ядерна частина для того
> самого формату модулів. Проєкт не пов'язаний ні з FreeBSD Project, ні з
> dynup/kpatch, ні з автором ядерної частини.

[English](README.md) · [Дизайн](docs/DESIGN.md) ·
[Аналіз коду ядра](docs/ANALYSIS.md) · [План робіт](TODO.md) ·
[Відстеження upstream](docs/UPSTREAM.md)

## Стан

**Експериментальний.** Live patching до FreeBSD ще не влито. Перед
завантаженням патча на машину, яка вам важлива, прочитайте
[docs/ANALYSIS.md](docs/ANALYSIS.md) і [docs/DESIGN.md](docs/DESIGN.md).
Лише amd64.

Модулі, які пише інструмент, вміють завантажувати три ядерні частини:

* гілка автора `gsoc-livepatch` (у розробці; щоб ядро з її вершини
  завантажилося, потрібне локальне виправлення, B10 у docs/ANALYSIS.md;
  його вносить `tools/b10-workaround.sh`).
  5 грудня 2026 року один невеликий патч пройшов на ній повний цикл у QEMU:
  збирання, завантаження, увімкнення, вимкнення, вивантаження
  ([docs/UPSTREAM.md](docs/UPSTREAM.md));
* код на рецензії D59491 (гілка `kpatch-backup`): `jmp` на вході функцій,
  довших за 5 байтів, записаний, поки всі процесори чекають. 6 грудня
  2026 року той самий цикл і 70 перемикань під навантаженням пройшли на
  ньому в QEMU;
* [`kernel/`](kernel/README.md) цього репозиторію: накладка на стокове дерево
  вихідного коду (`options LIVEPATCH`), написана за тим самим інтерфейсом і
  висновками аналізу: `jmp` на вході будь-якої функції від 5 байтів,
  перемикання з повною зупинкою, що сканує кожен стек ядра, вивантаження
  лише тоді, коли жоден потік уже не може виконувати код модуля
  ([docs/DESIGN.md](docs/DESIGN.md)).

Інструмент перевірено на синтетичному образі ядра та зі справжнім
`buildpatch(8)` з гілки автора.

## Як працює

1. Накладає патч на `/usr/src`.
2. Дізнається, у які об'єкти потрапляють змінені файли і якою командою
   вони компілюються. Якщо ядро зібране з `WITH_META_MODE`, це читається
   з `.meta`-файлів каталогу збирання: точна команда, якою bmake збирав
   об'єкт, і всі прочитані компілятором файли (з filemon(4); без нього
   заголовки беруться з `.depend.*`). Часові мітки при цьому не
   потрібні, а патч до того, з чого збирання генерує інші файли
   (`.m`-інтерфейс, скрипт лінкера), відхиляється. Інакше запускається
   `make -n` у каталозі збирання ядра. Спосіб можна задати явно:
   `--commands meta` або `--commands make`.
3. Компілює кожен з них двічі (з патчем і без) тією ж командою плюс
   `-ffunction-sections -fdata-sections`.
4. Порівнює об'єкти по функціях: код і нормалізовані релокації, тобто
   посилання за змістом, а не за зсувом.
5. Копіює змінені та нові функції в новий об'єкт. Посилання на незмінений
   код і дані ядра стають невизначеними символами: глобальні розв'язує
   лінкер kld, статичні — запис `PATCH_RELOC` з точною позицією символу.
6. Записує записи для ядра (`kpatch_info`: набори, функції, релокації),
   збирає `.ko` через `bsd.kmod.mk` і позначає посилання на статичні
   символи (з `--buildpatch` — через `buildpatch.mk` і `buildpatch(8)`).

Після цього дерево повертається до початкового стану разом із часовими
мітками файлів.

На ядрах з `WITNESS` або `INVARIANTS` макроси блокувань і перевірок
передають `__LINE__`, тож патч, що додає чи прибирає рядки, змінює код
усіх функцій нижче за текстом. Інструмент розпізнає такі функції і не
включає їх у патч (`line` у звіті): патч не торкається жодного рядка
їхнього тексту, а код відрізняється лише номерами рядків, які йдуть у
виклик і відповідають зсуву рядків патча. `--keep-line-only` включає їх
усе одно. На налагоджувальному ядрі це зменшило
`tests/realkernel/nanosleep.patch` з 16 функцій до 1.

Перевірки:

* GNU build-id ядра вшивається в патч; `--check-running` додатково звіряє
  його з `sysctl kern.build_id`;
* компілятор має бути той самий, що записаний у `.comment` образу
  `kernel.full`;
* кожна цільова функція має бути в `kernel.full` і підходити ядерній
  частині: для `kernel/` — щонайменше 5 байтів; для коду D59491
  (`kpatch-backup`) — довша за 5 байтів; для гілки автора `gsoc-livepatch`
  — довша за 5 байтів і починається з `push %rbp` (`kernel-info
  --functions` рахує, скільки функцій ядра підходить кожному правилу);
* `sympos` рахується за правилами **ядра** й передається явно. Це обходить
  розбіжність в upstream `buildpatch`, через яку може бути вибрано не той
  символ (пункт C1 в аналізі);
* зміни, які live-патч не може виразити, відхиляються: статичні дані,
  linker sets (SYSINIT/SYSCTL/MODULE/DPCPU/VNET), асемблер.

## Вимоги

* дерево `/usr/src` **на тому самому коміті, що й запущене ядро**, з
  ядерною частиною: `kernel/` цього репозиторію (`kernel/apply.sh /usr/src`,
  потім `options LIVEPATCH` у конфігурації ядра) або гілка автора;
* каталог збирання цього ядра (`kernel.full` і `.o`). Зберігайте його для
  кожного ядра, яке розгортаєте;
* `python3` 3.6+ (лише стандартна бібліотека), `patch(1)`, `make(1)`.

```
# конфігурація ядра, дерево з накладеним kernel/
options 	LIVEPATCH
```

Для гілки автора натомість додайте (пункт B3 аналізу):

```
makeoptions	CONF_CFLAGS="-mllvm -enable-shrink-wrap=false"
```

`kernel/` цього не потребує.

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

kpatch-build inspect --kernel kernel.full fix_foo.ko   # перевірити модуль
```

Повний список опцій наведено в [README.md](README.md#usage).

## Тести

```sh
python3 -m unittest discover -s tests -v
```

Потрібні `clang` і `ld.lld`. Для тесту сумісності зі справжнім `buildpatch`
потрібні мережа та заголовки libelf. Набір також проходить шляхи помилок
по одному (`tests/test_units.py`; виконується 99% рядків `kpb/`), читає
команди компіляції з `.meta`-файлів, написаних вручну, справжнім bmake
у meta-режимі (якщо його встановлено) і bmake з filemon(4) на FreeBSD
(збережені в `tests/fixtures/filemon`) (`tests/test_bmeta.py`), і подає
зіпсовані об'єктні файли, образи ядра, модулі, diff-и та `.meta`-файли
кожному читачеві ([tests/fuzz/](tests/fuzz/README.md), із зерном:
`KPB_FUZZ_SEED`, `KPB_FUZZ_N`): усе має закінчуватися однорядковою
помилкою; декодер довжин x86 звіряється з llvm-objdump на випадкових
байтах.

Перевірка на справжньому ядрі без FreeBSD-машини (хмарна сесія Ubuntu,
крос-збирання + QEMU): [docs/CLOUD-TEST.md](docs/CLOUD-TEST.md), скрипт
підготовки `tools/cloud-setup.sh`. Після першого налаштування
`tools/vmtest/run-cycle.sh` перезбирає ядро й патч і проганяє перевірки
у віртуальній машині приблизно за 4 хвилини; `--overlay` спершу накладає
`kernel/` на стокове дерево. `tests/realkernel/nanosleep.vm` перевіряє, що
набір не вмикається, поки потік спить у старій функції, і що патч пише в
статичну змінну ядра за правильною адресою; `tests/realkernel/stress.vm`
перемикає набір 200 разів під навантаженням і 30 разів завантажує та
вивантажує модуль, найкраще на ядрі `LIVEPATCH-DEBUG` (`WITNESS`,
`INVARIANTS`) з `SMP=4`. `run-cycle.sh --suite` проганяє їх усі за одне
завантаження віртуальної машини; вони проходять і на `LIVEPATCH-GENERIC`
(`GENERIC` з `options LIVEPATCH`). `tests/fuzz/fuzz.vm` подає
`kldload` 600 зіпсованих копій тестових модулів на налагоджувальному
ядрі: жодна не має спричинити паніку, лишитися завантаженою чи залишити
пам'ять, а ті, що мають бути відхилені, відхиляються.

## Автор і ліцензія

* Автор: Vladyslav V. Prodan
* Контакт: github.com/click0
* Ідея та підсистема live patching ядра: **Federico Angelilli**
  ([проєкт FreeBSD GSoC 2026 «Live-patching for the FreeBSD kernel»](https://wiki.freebsd.org/SummerOfCode2026Projects),
  Phabricator [D59491](https://reviews.freebsd.org/D59491))
* Версія: 0.1.0
* Ліцензія: BSD 3-Clause "New" or "Revised" License ([LICENSE](LICENSE));
  ядерна частина в `kernel/` — BSD 2-Clause ([kernel/LICENSE](kernel/LICENSE)),
  ліцензія, якої FreeBSD вимагає для нових внесків
* Рік: 2026
