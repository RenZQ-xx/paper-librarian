"""Public institution entry points from https://idp.ustc.edu.cn/ (no credentials)."""
from urllib.parse import urlencode

IDP = "https://idp.ustc.edu.cn/idp/shibboleth"


def _entry(endpoint, **params):
    return endpoint + "?" + urlencode(params)


# Only fixed publisher destinations. Never pass a user-supplied redirect into SSO.
LOGIN_URLS = {
    "Springer Nature Link": _entry("https://sp.springer.com/saml/login",
                                   idp=IDP, targetUrl="https://link.springer.com/"),
    "Nature": _entry("https://sp.nature.com/saml/login", idp=IDP, targetUrl="https://www.nature.com/"),
    "AIP Publishing": _entry("https://pubs.aip.org/Shibboleth.sso/Login", entityID=IDP),
    "IOPscience": _entry("https://myiopscience.iop.org/signin", origin="deeplink",
                         entity=IDP, target="https://iopscience.iop.org/"),
    "Taylor & Francis": _entry("https://www.tandfonline.com/action/ssostart", idp=IDP,
                               redirectUri="/?instName=University+of+Science+and+Technology+of+China"),
    "Wiley Online Library": _entry("https://onlinelibrary.wiley.com/action/ssostart",
                                   idp=IDP, redirectUri="https://onlinelibrary.wiley.com/"),
    "IEEE Xplore": _entry("https://ieeexplore.ieee.org/servlet/wayf.jsp",
                          entityId=IDP, url="https://ieeexplore.ieee.org/"),
    "ScienceDirect": _entry("https://auth.elsevier.com/ShibAuth/institutionLogin", entityID=IDP,
                             appReturnURL="https://www.sciencedirect.com/user/router/shib"
                                          "?targetURL=https%3A%2F%2Fwww.sciencedirect.com%2F"),
    "ACM Digital Library": _entry("https://dl.acm.org/action/ssostart", idp=IDP),
    "Oxford Academic": _entry("https://oup-sp.sams-sigma.com/Shibboleth.sso/Login",
                              entityID=IDP, target="https://oup-sp.sams-sigma.com/shib?"
                              "dest=https://www.academic.oup.com/SHIBBOLETH?dest=/"),
    "World Scientific": _entry("https://worldscientific.com/action/ssostart", idp=IDP,
                               redirectUri="/", federationId="urn:mace:shibboleth:carsifed"),
}

# These entries also support the existing automatic fallback to dedicated profiles. The public
# USTC portal lists Science's Atypon entry over HTTP; only use HTTPS here.
DEDICATED_LOGIN_URLS = {
    "Science": _entry("https://iam.atypon.com/action/ssostart", idp=IDP, redirectUri="/",
                      federationId="cstnet.xml", targetSP="https://www.science.org",
                      requesterId="https://www.science.org/shibboleth"),
    "Optica Publishing Group": _entry("https://opg.optica.org/openathens.cfm", entity=IDP),
}

# APS uses its own institution selector in the same browser.
SHARED_PUBLISHERS = frozenset(LOGIN_URLS) | frozenset(DEDICATED_LOGIN_URLS) | {"APS"}
# Institution endpoints and publisher landing hosts can differ. A homepage
# return only triggers inspection of the representative article.
RETURN_HOSTS = {
    "Springer Nature Link": "link.springer.com",
    "Nature": "www.nature.com",
    "AIP Publishing": "pubs.aip.org",
    "IOPscience": "iopscience.iop.org",
    "Taylor & Francis": "www.tandfonline.com",
    "Wiley Online Library": "onlinelibrary.wiley.com",
    "IEEE Xplore": "ieeexplore.ieee.org",
    "ScienceDirect": "www.sciencedirect.com",
    "ACM Digital Library": "dl.acm.org",
    "Oxford Academic": "academic.oup.com",
    "World Scientific": "www.worldscientific.com",
    "Science": "www.science.org",
    "Optica Publishing Group": "opg.optica.org",
    "APS": "journals.aps.org",
}
# Keep --extend-sso compatible without adding unverified publishers.
EXTENDED_SHARED: frozenset[str] = frozenset()

# Royal uses its article menu, without a standalone dashboard renewal URL.
ARTICLE_SSO = frozenset({"Royal Society"})
BROWSER_ONLY = frozenset({"arXiv", "Quantum", "Rinton Press"})
SHARED_DELIVERY = frozenset({"Trusted PDF", "MDPI", "LMU edoc", "De Gruyter Brill"})
BROWSER_ONLY |= SHARED_DELIVERY
SHARED_BROWSER = SHARED_PUBLISHERS | ARTICLE_SSO | BROWSER_ONLY
