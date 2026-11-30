@echo off
:: Resolve the repository root from this script location.
echo Switching to the repository root...
pushd "%~dp0\.." >nul
IF %ERRORLEVEL% NEQ 0 (
    echo Failed to switch to repository root.
    exit /b 1
)

:: 设置路径变量
SET PACKAGE_NAME=backtrader

:: 安装 requirements.txt 中的依赖
echo Installing dependencies from requirements.txt...
pip install -U -r requirements.txt
IF %ERRORLEVEL% NEQ 0 (
    echo Failed to install dependencies. Please check the requirements.txt file.
    popd >nul
    exit /b 1
)

:: 安装指定的包
echo Installing the %PACKAGE_NAME% package...
pip install -U --no-build-isolation .
IF %ERRORLEVEL% NEQ 0 (
    echo Failed to install the %PACKAGE_NAME% package.
    popd >nul
    exit /b 1
)

:: 运行 %PACKAGE_NAME% 测试用例，使用 4 个进程并行测试
echo Running %PACKAGE_NAME% tests...
:: pytest tests -n 4
pytest tests --ignore=tests/crypto_tests -n 8 --timeout=30
:: python tests/crypto_tests/test_binance_ma.py
:: python tests/crypto_tests/test_base_funding_rate.py
:: python tests/crypto_tests/test_data_strategy.py
:: python tests\crypto_tests\test_data_ma.py
IF %ERRORLEVEL% NEQ 0 (
    echo Test cases failed.
    popd >nul
    exit /b 1
)

:: 脚本完成
echo Script execution completed!
popd >nul

:: 暂停以查看输出
:: pause
