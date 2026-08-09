Fixing proxy headers
====================

If you are serving Hypercorn behind a proxy e.g. a load balancer the
client-address, scheme, and host-header will match that of the
connection between the proxy and Hypercorn rather than the user-agent
(client). However, most proxies provide headers with the original
user-agent (client) values which can be used to "fix" the headers to
these values.

Modern proxies should provide this information via a ``Forwarded``
header from `RFC 7239
<https://datatracker.ietf.org/doc/html/rfc7239>`_. However, this is
rare in practice with legacy proxies using a combination of
``X-Forwarded-For``, ``X-Forwarded-Proto`` and
``X-Forwarded-Host``. It is important that you chose the correct mode
(modern, or legacy) based on the proxy you use.

To use the proxy fix middleware behind a single modern proxy simply
wrap your app and serve the wrapped app,

.. code-block:: python

    from hypercorn.middleware import ProxyFixMiddleware

    fixed_app = ProxyFixMiddleware(app, mode="modern", trusted_hops=1)

.. warning::

    The proxy fix middleware must run before the wrapped framework.
    Do not register it through a framework's middleware API, because
    the framework may modify the ASGI scope before the proxy fix runs.

.. warning::

    The mode and number of trusted hops must match your setup or the
    user-agent (client) may be trusted and hence able to set
    alternative for, proto, and host values. This can, depending on
    your usage in the app, lead to security vulnerabilities.

The ``trusted_hops`` argument should be set to the number of proxies
that are chained in front of Hypercorn. You should set this to how
many proxies are setting the headers so the middleware knows what to
trust.

Some load balancers, such as those on GCP and AWS, set a single
``X-Forwarded-Proto`` (and ``X-Forwarded-Host``) value rather than one
value per proxy, even when ``X-Forwarded-For`` has an entry for each
proxy. For such setups set ``for_hops``, ``proto_hops`` and/or
``host_hops`` to the number of values those headers carry.

To use the proxy fix middleware behind a legacy proxy that sets
a single proto value, but has two hops for for,

.. code-block:: python

    from hypercorn.middleware import ProxyFixMiddleware

    fixed_app = ProxyFixMiddleware(app, mode="legacy", for_hops=2, proto_hops=1)

