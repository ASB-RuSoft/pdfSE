# pdfSE — окружение, сборка и RPM (Python 3.9, PySide6)
VENV       := .venv
PY         := $(VENV)/bin/python
PIP        := $(VENV)/bin/pip
WHEELHOUSE := packaging/wheelhouse

.PHONY: venv gui-shot wheelhouse sdist build-rpm lint-rpm clean

# Офлайн-окружение: venv + все зависимости из локального wheelhouse (без интернета).
# python3 -m venv бутстрапит pip/setuptools через ensurepip; wheel ставится для
# офлайн-сборки собственного пакета (--no-build-isolation).
venv:
	python3 -m venv $(VENV)
	$(PIP) install --no-index --find-links $(WHEELHOUSE) -r requirements.txt
	$(PIP) install --no-index --find-links $(WHEELHOUSE) wheel
	$(PIP) install --no-index --no-build-isolation .

# Скриншот экрана приложения (offscreen, без дисплея): make gui-shot [TILE=filters]
# -> /tmp/pdfse-<tile>.png. TILE: start (по умолчанию) или ключ из TILES.
# PYTHONPATH=src — всегда свежий исходный код, без переустановки в venv.
TILE   ?= start
gui-shot:
	QT_QPA_PLATFORM=offscreen PYTHONPATH=src $(PY) -m pdfse \
		--screenshot /tmp/pdfse-$(TILE).png \
		$(if $(filter-out start,$(TILE)),--tile $(TILE))

# Пересоздать wheelhouse/ — нужен интернет и доступный pip; повторять только
# при смене версий в requirements.txt.
wheelhouse:
	python3 -m pip download -r requirements.txt --only-binary=:all: -d $(WHEELHOUSE)
	python3 -m pip download wheel --only-binary=:all: -d $(WHEELHOUSE)

# ------------------------------------------------------------------ RPM
VERSION    := 0.2.97
RPM_TOPDIR := $(HOME)/rpmbuild

# Tarball проекта (только git-трекаемые файлы; wheelhouse внутри избыточен —
# %build берёт его из SOURCES, но на корректность сборки это не влияет).
sdist:
	mkdir -p $(RPM_TOPDIR)/SOURCES
	git archive --format=tar.gz --prefix=pdfSE-$(VERSION)/ \
		-o $(RPM_TOPDIR)/SOURCES/pdfSE-$(VERSION).tar.gz HEAD

# Сборка RPM: wheelhouse кладём в SOURCES, spec берёт его через %{_topdir}/SOURCES.
# Подпись GPG — на релизе (ключ организации), здесь сборка без подписи.
# BUILD чистим: venv из %{_builddir} переживает пересборки, и старые .pyc/mtree
# дают rpmlint-ошибки python-bytecode-inconsistent-mtime.
build-rpm: sdist
	mkdir -p $(RPM_TOPDIR)/{BUILD,BUILDROOT,RPMS,SRPMS}
	rm -rf $(RPM_TOPDIR)/BUILD $(RPM_TOPDIR)/BUILDROOT
	rm -rf $(RPM_TOPDIR)/SOURCES/wheelhouse
	cp -r packaging/wheelhouse $(RPM_TOPDIR)/SOURCES/
	rpmbuild -bb --define "_topdir $(RPM_TOPDIR)" packaging/pdfSE.spec

# rpmlint с фильтром на два осознанных класса (см. packaging/rpmlint.conf).
lint-rpm:
	rpmlint -f packaging/rpmlint.conf \
		$(RPM_TOPDIR)/RPMS/x86_64/pdfSE-$(VERSION)-*.x86_64.rpm

clean:
	rm -rf $(VENV) build dist src/*.egg-info *.egg-info
