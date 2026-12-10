from setuptools import find_packages, setup

setup(
    name="pdfse",
    version="0.2.97",
    description="Локальный PDF-редактор",
    python_requires=">=3.9",
    package_dir={"": "src"},
    packages=find_packages(where="src"),
    package_data={"pdfse": ["icons/*.png", "icons/tile_icons/*.png",
                            "icons/action_icons/*.png"]},
)
