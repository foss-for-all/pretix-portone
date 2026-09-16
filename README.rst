PortOne
==========================

This is a plugin for `pretix`_.

Accept payments via `PortOne`_: card, Kakao Pay, Naver Pay, Toss Pay and PayPal.

Scope
-----

* PortOne V2 API only.
* Card, easy pay (Kakao Pay / Naver Pay / Toss Pay) and PayPal. No virtual account yet.
* Foreign-issued cards (Visa/Mastercard/UnionPay) need no plugin changes -- ask your PG to add an
  overseas-card rider to your existing contract, it uses the same card channel.

Setup
-----

1. Create a PortOne account and store at `admin.portone.io <https://admin.portone.io>`_.

2. Add a channel (a test channel needs no PG contract) and note its ``storeId`` and channel key.

3. Generate a V2 API secret under Integration Info > API Keys.

4. Register a webhook at ``https://<your-domain>/<organizer>/<event>/portone/webhook/`` and note its
   signing secret.

5. Enable the plugin for your event and fill in these values under the payment provider's settings.

PayPal needs its own separate PortOne channel, plus a manually-maintained KRW-to-USD rate (PayPal doesn't
settle in KRW). Naver Pay can optionally use a second, direct channel instead of the default Nice Payments
route, to avoid a popup-blocking issue. Both are optional settings fields on the plugin.

Going live needs a PG contract (Toss Payments, KG Inicis, Nice Payments, ...) -- event ticketing is a
PortOne "high-risk industry" category, so not every PG accepts it automatically.

Development setup
-----------------

1. Make sure that you have a working `pretix development setup`_.

2. Clone this repository.

3. Activate the virtual environment you use for pretix development.

4. Execute ``python setup.py develop`` within this directory to register this application with pretix's plugin registry.

5. Execute ``make`` within this directory to compile translations.

6. Restart your local pretix server. You can now use the plugin from this repository for your events by enabling it in
   the 'plugins' tab in the settings.

This plugin has CI set up to enforce a few code style rules. To check locally, you need these packages installed::

    pip install flake8 isort black

To check your plugin for rule violations, run::

    black --check .
    isort -c .
    flake8 .

You can auto-fix some of these issues by running::

    isort .
    black .

To automatically check for these issues before you commit, you can run ``.install-hooks``.


Security
--------

Report security issues to sumoon@seoulsaram.org, not the public issue tracker.


License
-------

Copyright 2026 Sungjoon Moon

Released under the terms of the Apache License 2.0



.. _pretix: https://github.com/pretix/pretix
.. _PortOne: https://developers.portone.io
.. _pretix development setup: https://docs.pretix.eu/en/latest/development/setup.html
