backtrader.brokers package
==========================

.. automodule:: backtrader.brokers
   :members:
   :show-inheritance:
   :undoc-members:

Matching Subsystem
------------------

``backtrader.brokers.matching`` provides the matching engine used by
:class:`backtrader.brokers.tickbroker.TickBroker`: order matching, exchange and
queue-position models, latency simulation, state tracking and bounded event
recording.  It was renamed from ``backtrader.brokers.hft`` in iteration 75 to
describe its responsibility rather than a market segment; the public symbols are
still re-exported from ``backtrader.brokers``.  Modules in this package implement
simulated matching only: they do not establish account authority or order
acceptance with any venue.

Submodules
----------

.. toctree::
   :maxdepth: 4

   backtrader.brokers.bbroker
