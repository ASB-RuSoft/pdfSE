%define appdir /opt/%{name}
# venv содержит ELF-библиотеки (PySide6/Qt) — отключаем автогенерацию debuginfo
%define debug_package %{nil}

Name:           pdfSE
Version:        0.2.97
# Release растёт при пересборке той же версии (например, поправка в самом RPM);
# Version — при новых фиксах/функциях. ПЕРЕД make build-rpm версию коммитить:
# sdist строится из git archive HEAD.
Release:        2
Summary:        Local PDF editor: merge, filters, B/W, HEIC/HEIF
Summary(ru_RU):  Локальный PDF-редактор: склейка, фильтры, ЧБ, HEIC/HEIF
License:        GPL-3.0-or-later AND LGPL-3.0-only
URL:            https://github.com/ASB-RuSoft/pdfSE
Source0:        %{name}-%{version}.tar.gz
BuildRequires:  python3
# ffmpeg — обязательная зависимость (съёмка с V4L2-камеры): dnf ставит его вместе
# с pdfSE. При удалении pdfSE ffmpeg на системе ОСТАЁТСЯ: `dnf remove` зависимости
# не трогает, их снимает только явный `dnf autoremove`.
Requires:       ffmpeg
# ШРИФТЫ ЭМОДЗИ НЕ ЗАВИСИМОСТЬ (ни Requires, ни Recommends): иконки кнопок —
# PNG внутри пакета (icons/action_icons/, заморозка make_icons.py --actions),
# рантайм системные шрифты не трогает. Шрифты нужны ТОЛЬКО на dev-машине для
# воспроизводимой перегенерации; ставить вручную.
# ВАЖНО про Requires: dnf помечает установленный по зависимости пакет как
# «зависимый» и при `dnf remove pdfSE` сносит его каскадом (clean_requirements_on_remove
# по умолчанию). Для ffmpeg это осознанно (он нужен для работы камеры), остальные —
# только Recommends/tweak-модули, которые dnf каскадом не снимает.
Recommends:     ghostscript
# OCR-плитка: tesseract + языковые пакеты rus/eng. Сканер — SANE
# (sane-backends, scanimage уже в ОС). tesseract — Recommends (не Suggests):
# dnf подтянет сам при установке pdfSE, иначе плитка молча не работает на чистой
# системе; без него приложение работает и подсказывает, что поставить.
# (продолжение строк `\` в тэгах spec НЕ РАБОТАЕТ — перечисляем на строках)
Recommends:     tesseract, tesseract-langpack-rus, tesseract-langpack-eng
Suggests:       libreoffice-writer, libreoffice-calc, libreoffice-impress
# Алиас имени для установки в нижнем регистре: имена RPM регистрозависимы, dnf
# разрешает установку и удаление по виртуальным provides (стандартный механизм).
Provides: pdfse = %{version}-%{release}
# auditwheel-vendored библиотеки (pillow.libs/, pillow_heif.libs/): requires несут
# версионные теги символов, а авто-provides — только базовую версию, поэтому пакет
# сам себя не удовлетворяет и не ставится. Хэши стабильны: wheelhouse зафиксирован
# в git; при смене версий в requirements.txt обновить строки ниже.
Provides: libpng16-ade663c1.so.16.47.0(PNG16_0)(64bit)
Provides: libtiff-5df1d27b.so.6.1.0(LIBTIFF_4.0)(64bit)
Provides: libmvec-2-06864e43.28.so(GLIBC_2.22)(64bit)
Provides: libjpeg-b82026ff.so.62.4.0(LIBJPEG_6.2)(64bit)
Provides: liblzma-64b7ab39.so.5.8.1(XZ_5.0)(64bit)
# auditwheel-vendored копия libmvec из glibc 2.28 (pillow_heif.libs/, требует её
# libx265) несёт VERNEED GLIBC_PRIVATE к ld-linux. Ни один пакет AlterOS этот тег
# не предоставляет, а системный rpm 4.16 не умеет %auto.req (нужен 4.18+). На
# рантайме требование удовлетворяет сам загрузчик: системный /lib64/libmvec.so.1
# несёт тот же VERNEED и работает. Без явного Provides RPM не устанавливается.
Provides: ld-linux-x86-64.so.2(GLIBC_PRIVATE)(64bit)

%description
A local PDF editor for AlterOS: merge/split/rotate/reorder pages,
compression, password protection, image filters (one-click color to B/W,
brightness/contrast sliders with live preview), and conversion of documents
and images in all common formats including HEIC/HEIF. Fully offline: all
Python dependencies ship inside a venv built from the local wheelhouse
(no internet needed for build or install).

%description -l ru_RU
Локальный PDF-редактор для AlterOS: склейка/разрезание/поворот страниц,
сжатие, пароль, фильтры изображений (одной кнопкой цвет в ЧБ, ползунки
яркости/контраста), конвертация документов и изображений во все
распространённые форматы, включая HEIC/HEIF. Полностью офлайн: все
Python-зависимости идут в venv из локального wheelhouse (без интернета при
сборке и установке).

%prep
%autosetup -n %{name}-%{version}

%build
# venv строим ВНУТРИ дерева сборки (в секцию install переносится целиком):
# колесо PySide6 и все зависимости — из SOURCES/wheelhouse, --no-index = без интернета.
# ВАЖНО: в комментариях spec нельзя упоминать имена секций с процентом
# (install/build и т.п.) — парсер rpm воспринимает это как повтор секции.
python3 -m venv %{_builddir}/venv
%{_builddir}/venv/bin/pip install --no-index \
    --find-links %{_topdir}/SOURCES/wheelhouse wheel
%{_builddir}/venv/bin/pip install --no-index \
    --find-links %{_topdir}/SOURCES/wheelhouse -r requirements.txt
# само приложение (setup.py; setuptools из ensurepip не понимает PEP 621)
%{_builddir}/venv/bin/pip install --no-index --no-build-isolation .
# чистим bytecode: brp-python-bytecompile скомпилирует всё заново с
# согласованными mtime (в колёсах бывают чужие .pyc, напр. cpython-311)
find %{_builddir}/venv -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
# pip/setuptools/wheel/packaging нужны только для сборки venv: ни приложение, ни
# его runtime-зависимости их не импортируют (проверено по site-packages). CLI-утилиты
# pyside6-*/pymupdf и PySide6/{scripts,include,typesystems,assistant,lrelease,doc},
# Qt/libexec/{rcc,uic} — dev-инструменты Qt, чистое QtWidgets-приложение их не
# использует. Вырезание ~14 МБ.
SP=%{_builddir}/venv/lib/python3.9/site-packages
rm -rf $SP/pip $SP/pip-*.dist-info \
       $SP/setuptools $SP/setuptools-*.dist-info $SP/pkg_resources \
       $SP/wheel $SP/wheel-*.dist-info $SP/packaging $SP/packaging-*.dist-info
rm -f %{_builddir}/venv/bin/pip %{_builddir}/venv/bin/pip3 \
      %{_builddir}/venv/bin/pip3.9 %{_builddir}/venv/bin/wheel \
      %{_builddir}/venv/bin/pymupdf %{_builddir}/venv/bin/pyside6-*
# Остатки setuptools после вырезания: .pth-файл активен только при
# SETUPTOOLS_USE_DISTUTILS=local (в runtime не задан) — мёртвый код.
rm -rf $SP/_distutils_hack $SP/distutils-precedence.pth
# direct_url.json несёт абсолютный путь build-дерева (file:///…/BUILD/…) —
# в пакет не должен попадать путь сборки; runtime его не читает.
rm -f $SP/pdfse-*.dist-info/direct_url.json
rm -rf $SP/PySide6/scripts $SP/PySide6/include $SP/PySide6/typesystems \
       $SP/PySide6/assistant $SP/PySide6/lrelease $SP/PySide6/doc \
       $SP/PySide6/support $SP/PySide6/Qt/libexec/rcc $SP/PySide6/Qt/libexec/uic
# Qt SQL-драйвер «mimer» тянет несуществующий в AlterOS libmimerapi.so —
# приложение QSql не использует, плагин вырезаем (иначе RPM не установится).
rm -rf %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/sqldrivers
# «Мёртвые» Qt-компоненты: требуют библиотеки, которых НЕТ в PySide6-Essentials
# (Qt 3D, WebEngine из Addons, VirtualKeyboard, EglFS-KMS, QML-модули). Приложение
# — чистый QtWidgets, всё перечисленное не используется; иначе RPM не установится.
# Дерево qml/ вырезаем целиком: в нём все проблемные QML-плагины (Scene2D/3D,
# Pdf, StateMachine, Shapes, VirtualKeyboard, WaylandCompositor).
rm -rf %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/qml
rm -f %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/designer/libqwebengineview.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/egldeviceintegrations/libqeglfs-kms-integration.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/imageformats/libqpdf.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/qmltooling/libqmldbg_quick3dprofiler.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so
# QML/Quick-стек, Qt Designer и QML-тулинг — приложение чистый QtWidgets, всё
# перечисленное не используется (проверено ldd по всем .so venv: в цепочке импортов
# QtCore/QtGui/QtWidgets на них нет ни одной ссылки). Вырезание ~60 МБ.
rm -rf %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/qmllint \
       %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/qmltooling \
       %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/designer \
       %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/plugins/wayland-graphics-integration-server
rm -f %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/lib/libQt6Qml*.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/lib/libQt6Quick*.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/lib/libQt6Labs*.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/lib/libQt6Designer*.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/lib/libQt6WaylandCompositor.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/lib/libQt6WaylandEglCompositorHwIntegration.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/QtQml.abi3.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/QtQuick.abi3.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/QtQuickControls2.abi3.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/QtQuickTest.abi3.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/QtQuickWidgets.abi3.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/QtDesigner.abi3.so \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/libpyside6qml.abi3.so* \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/qmlls \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/libexec/qmlcachegen \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/libexec/qmlimportscanner \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/Qt/libexec/qmltyperegistrar \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/designer \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/linguist \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/lupdate \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/qmlformat \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/qmllint \
      %{_builddir}/venv/lib/python3.9/site-packages/PySide6/svgtoqml

%install
rm -rf %{buildroot}
install -d %{buildroot}%{appdir}
cp -a %{_builddir}/venv %{buildroot}%{appdir}/venv
# brp-mangle-shebangs (RHEL/AlterOS) роняет сборку на неоднозначном шбанге
# «#!/usr/bin/env python» (встречается в колёсах: pip/_vendor, PySide6/scripts) —
# приводим все такие файлы к env python3.
find %{buildroot}%{appdir}/venv -type f \
    -exec grep -l -m1 '^#!/usr/bin/env python$' {} + 2>/dev/null | while read -r f; do
        sed -i '1s|^#!/usr/bin/env python$|#!/usr/bin/env python3|' "$f"
    done || true
# console-скрипты pip несут абсолютный шбанг на build-venv (пути из %{_builddir}) —
# переписываем на путь установки, иначе скрипты /opt/pdfSE/venv/bin/* не работают.
find %{buildroot}%{appdir}/venv/bin -type f | while read -r f; do
    if head -n1 "$f" 2>/dev/null | grep -q '^#!.*venv/bin/python'; then
        sed -i "1s|^#!.*|#!%{appdir}/venv/bin/python3|" "$f"
    fi
done
# файлы с шбангом обязаны быть исполняемыми (rpmlint: non-executable-script)
find %{buildroot}%{appdir}/venv -type f ! -perm -u+x \
    -exec grep -l -m1 '^#!' {} + 2>/dev/null | while read -r f; do
        chmod +x "$f"
    done || true
# hicolor-каталоги — строго в GTK-конвенции `NxN` (не KDE-стиль `Npx`:
# Cinnamon/GTK такие иконки не находят)
install -d %{buildroot}%{_bindir} \
          %{buildroot}%{_datadir}/applications \
          %{buildroot}%{_datadir}/icons/hicolor/{16x16,24x24,32x32,48x48,64x64,128x128,256x256,512x512}/apps
printf '#!/bin/sh\nexec %s/venv/bin/python -m pdfse "$@"\n' "%{appdir}" \
    > %{buildroot}%{_bindir}/%{name}
chmod 755 %{buildroot}%{_bindir}/%{name}
install -m 644 packaging/desktop/%{name}.desktop %{buildroot}%{_datadir}/applications/
for size in 16 24 32 48 64 128 256 512; do
    install -m 644 "packaging/desktop/icons/${size}x${size}/apps/%{name}.png" \
        "%{buildroot}%{_datadir}/icons/hicolor/${size}x${size}/apps/"
done

# НО %post в этом пакете быть НЕ ДОЛЖНО: любой %post + наличие .so (Qt в venv)
# даёт rpmlint postin-without-ldconfig (ошибки).

%files
%license LICENSE licenses/gpl-3.0.txt licenses/lgpl-3.0.txt
# сам каталог /opt/pdfSE в пакете — иначе после rpm -e остаётся пустая «сирота»
%dir %{appdir}
%{appdir}/*
%{_bindir}/%{name}
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/*/apps/%{name}.png

%changelog
* Fri Dec 11 2026 pdfSE maintainer <maintainer@localhost> - 0.2.97-2
- Пересборка той же версии: исправлен URL в метаданных RPM на
  https://github.com/ASB-RuSoft/pdfSE (был плейсхолдер OWNER).
- В пакет добавлены полные тексты лицензий GPL-3.0 и LGPL-3.0 (licenses/).
* Thu Dec 10 2026 pdfSE maintainer <maintainer@localhost> - 0.2.97-1
- Локальный PDF-редактор для AlterOS (RPM, PySide6, Python 3.9): склейка,
  поворот, порядок и удаление страниц, выборка диапазона; фильтры (ЧБ,
  яркость/контраст/насыщенность/резкость) с live-превью; A4; водяной знак;
  нумерация страниц; визуальные подписи; OCR (рус/англ) в searchable PDF/TXT;
  PDF-в-изображения; сжатие; пароль; импорт PDF/документов/изображений (вкл.
     HEIC)/сканов; печать (CUPS).
- Мультивыделение страниц Ctrl/Shift/рамкой: поворот и фильтры применяются
  к выделенным; сохранение — в папке открытого файла; настройки водяного
  знака и нумерации сохраняются до закрытия приложения.
