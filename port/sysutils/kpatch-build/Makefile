PORTNAME=	kpatch-build
DISTVERSIONPREFIX=	v
DISTVERSION=	0.4.1
CATEGORIES=	sysutils

MAINTAINER=	admin@support.od.ua
COMMENT=	Build kernel live-patch modules from source diffs
WWW=		https://github.com/click0/freebsd-kpatch-build

LICENSE=	BSD2CLAUSE BSD3CLAUSE
LICENSE_COMB=	multi
LICENSE_FILE_BSD2CLAUSE=	${WRKSRC}/kernel/LICENSE
LICENSE_FILE_BSD3CLAUSE=	${WRKSRC}/LICENSE

ONLY_FOR_ARCHS=	aarch64 amd64
ONLY_FOR_ARCHS_REASON=	reads and writes kernels and modules of these only

USES=		python:3.11+,run shebangfix
USE_GITHUB=	yes
GH_ACCOUNT=	click0
GH_PROJECT=	freebsd-kpatch-build

SHEBANG_FILES=	kpatch-build

NO_BUILD=	yes
SUB_FILES=	kpatch-build pkg-message
SUB_LIST=	PYTHON_CMD=${PYTHON_CMD}

PLIST_FILES=	bin/kpatch-build
PORTDATA=	*
PORTDOCS=	*

OPTIONS_DEFINE=	DOCS

KPB_DOCS=	CHANGELOG.md README.md README.uk.md docs/DESIGN.md \
		docs/DESIGN.uk.md docs/HOW-IT-WORKS.md \
		docs/HOW-IT-WORKS.uk.md docs/PUBLISHING.md \
		docs/PUBLISHING.uk.md docs/how-it-works.html

do-install:
	${INSTALL_SCRIPT} ${WRKDIR}/kpatch-build ${STAGEDIR}${PREFIX}/bin
	${MKDIR} ${STAGEDIR}${DATADIR}/kpb
	${INSTALL_SCRIPT} ${WRKSRC}/kpatch-build ${STAGEDIR}${DATADIR}
	${INSTALL_DATA} ${WRKSRC}/kpb/*.py ${STAGEDIR}${DATADIR}/kpb
	cd ${WRKSRC} && ${COPYTREE_SHARE} kernel ${STAGEDIR}${DATADIR}

do-install-DOCS-on:
	${MKDIR} ${STAGEDIR}${DOCSDIR}
	${INSTALL_DATA} ${KPB_DOCS:S|^|${WRKSRC}/|} ${STAGEDIR}${DOCSDIR}

.include <bsd.port.mk>
