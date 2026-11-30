#!/usr/bin/env python
"""TA-Lib Integration Module - Wrapper for TA-Lib indicators.

This module provides integration with TA-Lib (Technical Analysis Library),
allowing the use of TA-Lib's extensive collection of technical indicators
within backtrader.

Note:
    TA-Lib must be installed separately for this module to work.

Classes:
    _TALibIndicator: Base class for TA-Lib indicators.

Example:
    Using TA-Lib indicators in a strategy:
    >>> import backtrader as bt
    >>> class MyStrategy(bt.Strategy):
    ...     def __init__(self):
    ...         # Create TA-Lib indicators in strategy initialization
    ...         self.sma = bt.talib.SMA(self.data.close, timeperiod=20)
    ...         self.rsi = bt.talib.RSI(self.data.close, timeperiod=14)
    ...
    ...     def next(self):
    ...         # Use indicator values in trading logic
    ...         if self.data.close[0] > self.sma[0] and self.rsi[0] < 70:
    ...             self.buy()
    >>> cerebro = bt.Cerebro()
    >>> cerebro.addstrategy(MyStrategy)
    >>> data = bt.feeds.GenericCSVData(dataname='data.csv')
    >>> cerebro.adddata(data)
"""

# The modules below should/must define __all__ with the objects wishes
# or prepend an "_" (underscore) to private classes/variables

import sys

from .indicator import Indicator

# If import talib is successful, run the code below else, otherwise run the code in except
try:
    import talib
except ImportError:
    __all__ = []  # talib is not available
else:
    import numpy as np  # talib dependency
    import talib.abstract

    # MA_Type
    MA_Type = talib.MA_Type

    # Reverse TA_FUNC_FLAGS dict
    # Reverse the TA_FUNC_FLAGS dictionary
    R_TA_FUNC_FLAGS = dict(
        zip(talib.abstract.TA_FUNC_FLAGS.values(), talib.abstract.TA_FUNC_FLAGS.keys(), strict=True)
    )

    FUNC_FLAGS_SAMESCALE = 16777216
    FUNC_FLAGS_UNSTABLE = 134217728
    FUNC_FLAGS_CANDLESTICK = 268435456
    # Reverse the TA_OUTPUT_FLAGS dictionary
    R_TA_OUTPUT_FLAGS = dict(
        zip(
            talib.abstract.TA_OUTPUT_FLAGS.values(),
            talib.abstract.TA_OUTPUT_FLAGS.keys(),
            strict=True,
        )
    )

    OUT_FLAGS_LINE = 1
    OUT_FLAGS_DOTTED = 2
    OUT_FLAGS_DASH = 4
    OUT_FLAGS_HISTO = 16
    OUT_FLAGS_UPPER = 2048
    OUT_FLAGS_LOWER = 4096

    # talib indicator base class - remove metaclass, use normal inheritance
    class _TALibIndicator(Indicator):
        CANDLEOVER = 1.02  # 2% over
        CANDLEREF = 1  # Open, High, Low, Close (0, 1, 2, 3)

        _KNOWN_UNSTABLE = ["SAR"]

        def __init__(self, *args, **kwargs):
            """Initialize the TALib indicator.

            Args:
                *args: Positional arguments.
                **kwargs: Keyword arguments for indicator parameters.
            """
            # First call parent class initialization
            super().__init__(*args, **kwargs)

            # Execute logic originally in dopostinit
            self._init_talib_indicator()

        def _init_talib_indicator(self):
            """Initialize specific settings for TALib indicator"""
            # Get the minimum period by using the abstract interface and params
            # Get the required minimum period through abstract interface and parameters
            if hasattr(self, "_tabstract"):
                # ``Indicator`` contributes Backtrader-wide compatibility
                # parameters (for example ``period`` and ``movav``) to the
                # merged parameter schema.  TA-Lib functions only accept the
                # parameters declared by their abstract function, so passing
                # the complete schema leaks unrelated keywords into the C
                # wrapper (``talib.SMA(..., period=...)`` is invalid).
                self._ta_parameter_names = tuple(self._tabstract.get_parameters())
                self._tabstract.set_function_args(**self._ta_kwargs())
                self._lookback = lookback = self._tabstract.lookback + 1
                self.updateminperiod(lookback)
                if (
                    getattr(self, "_unstable", False)
                    or self.__class__.__name__ in self._KNOWN_UNSTABLE
                ):
                    self._lookback = 0

                # findowner is used to discover _obj's parent class, but is an instance of bt.Cerebro
                # cerebro = bt.metabase.findowner(self, bt.Cerebro)
                tafuncinfo = self._tabstract.info
                self._tafunc = getattr(talib, tafuncinfo["name"], None)

        def _ta_kwargs(self):
            """Return only the keyword arguments accepted by this TA-Lib function."""
            params = self.p._getkwargs()
            return {name: params[name] for name in self._ta_parameter_names if name in params}

        # Class method
        @classmethod
        def _subclass(cls, name):
            # Module where the class has to end (namely this one)
            # Class module
            clsmodule = sys.modules[cls.__module__]

            # Create an abstract interface to get lines names
            # Get line names through abstract interface
            _tabstract = talib.abstract.Function(name)
            # Variables about the info learnt from func_flags
            iscandle = False
            unstable = False

            # Prepare plotinfo
            # Prepare plotting information
            plotinfo = {}
            fflags = _tabstract.function_flags or []
            for fflag in fflags:
                rfflag = R_TA_FUNC_FLAGS[fflag]
                if rfflag == FUNC_FLAGS_SAMESCALE:
                    plotinfo["subplot"] = False
                elif rfflag == FUNC_FLAGS_UNSTABLE:
                    unstable = True
                elif rfflag == FUNC_FLAGS_CANDLESTICK:
                    plotinfo["subplot"] = False
                    plotinfo["plotlinelabels"] = True
                    iscandle = True

            # Prepare plotlines
            # Prepare plotting lines
            lines = _tabstract.output_names
            output_flags = _tabstract.output_flags
            plotlines = {}
            samecolor = False
            for lname in lines:
                oflags = output_flags.get(lname, None)
                pline = {}
                for oflag in oflags or []:
                    orflag = R_TA_OUTPUT_FLAGS[oflag]
                    if orflag & OUT_FLAGS_LINE:
                        if not iscandle:
                            pline["ls"] = "-"
                        else:
                            pline["_plotskip"] = True  # do not plot candles

                    elif orflag & OUT_FLAGS_DASH:
                        pline["ls"] = "--"
                    elif orflag & OUT_FLAGS_DOTTED:
                        pline["ls"] = ":"
                    elif orflag & OUT_FLAGS_HISTO:
                        pline["_method"] = "bar"

                    if samecolor:
                        pline["_samecolor"] = True

                    if orflag & OUT_FLAGS_LOWER:
                        samecolor = False

                    elif orflag & OUT_FLAGS_UPPER:
                        samecolor = True  # last: other values in loop are seen

                if pline:  # the dict has something
                    plotlines[lname] = pline
            # If it is a candlestick
            if iscandle:
                # This is the line that will be plotted when the output of the
                # indicator is a candle. The values of a candle (100) will be
                # used to plot a sign above the maximum of the bar which
                # produces the candle
                pline = {}
                pline["_name"] = name  # plotted name
                lname = "_candleplot"  # change name
                lines.append(lname)
                pline["ls"] = ""
                pline["marker"] = "d"
                pline["markersize"] = "7.0"
                pline["fillstyle"] = "full"
                plotlines[lname] = pline

            # Prepare dictionary for subclassing
            # Prepare dictionary for creating subclass
            clsdict = {
                "__module__": cls.__module__,
                "__doc__": str(_tabstract),
                "_tabstract": _tabstract,  # keep ref for lookback calcs
                "_iscandle": iscandle,
                "_unstable": unstable,
                "params": _tabstract.get_parameters(),
                "lines": tuple(lines),
                "plotinfo": plotinfo,
                "plotlines": plotlines,
            }
            newcls = type(str(name), (cls,), clsdict)  # subclass
            setattr(clsmodule, str(name), newcls)  # add to module

        # oncestart
        def oncestart(self, start, end):
            """Called at the start of batch processing mode.

            Args:
                start: Starting index for processing.
                end: Ending index for processing.
            """
            # if not ... a call with a single value to once will happen

        # Run once
        def once(self, start, end):
            """Calculate indicator values for all bars at once.

            This batch processing mode is faster than bar-by-bar calculation.

            Args:
                start: Starting index for processing.
                end: Ending index for processing.
            """
            import array

            # prepare the data arrays - single shot
            narrays = [np.array(x.lines[0].array) for x in self.datas]
            # Execute
            output = self._tafunc(*narrays, **self._ta_kwargs())

            fsize = self.size()
            lsize = fsize - getattr(self, "_iscandle", False)
            if lsize == 1:  # only 1 output, no tuple returned
                self.lines[0].array = array.array("d", output)

                if fsize > lsize:  # candle is present
                    candleref = narrays[self.CANDLEREF] * self.CANDLEOVER
                    output2 = candleref * (output / 100.0)
                    self.lines[1].array = array.array("d", output2)

            else:
                for i, o in enumerate(output):
                    self.lines[i].array = array.array("d", o)

        # Run for each bar
        def next(self):
            """Calculate indicator value for the current bar.

            Called once per bar during event-based processing mode.
            """
            # prepare the data arrays - single shot
            size = getattr(self, "_lookback", None) or len(self)
            narrays = [np.array(x.lines[0].get(size=size)) for x in self.datas]

            out = self._tafunc(*narrays, **self._ta_kwargs())

            fsize = self.size()
            lsize = fsize - getattr(self, "_iscandle", False)
            if lsize == 1:  # only 1 output, no tuple returned
                self.lines[0][0] = o = out[-1]

                if fsize > lsize:  # candle is present
                    candleref = narrays[self.CANDLEREF][-1] * self.CANDLEOVER
                    o2 = candleref * (o / 100.0)
                    self.lines[1][0] = o2

            else:
                for i, o in enumerate(out):
                    self.lines[i][0] = o[-1]

    # When importing the module do an automatic declaration of the indicators
    tafunctions = talib.get_functions()
    for tafunc in tafunctions:
        _TALibIndicator._subclass(tafunc)

    __all__ = tafunctions + ["MA_Type", "_TALibIndicator"]
