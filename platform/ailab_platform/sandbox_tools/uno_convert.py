"""Convert one file through the sandbox's private LibreOffice listener."""

import os
import pathlib
import sys
import time


def prop(name, value):
    from com.sun.star.beans import PropertyValue

    item = PropertyValue()
    item.Name, item.Value = name, value
    return item


def main():
    import uno

    source, output, filter_name = sys.argv[1:]
    context = uno.getComponentContext()
    resolver = context.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", context)
    pipe = os.environ.get("AILAB_LO_PIPE", "ailab")
    deadline = time.monotonic() + 10
    while True:
        try:
            remote = resolver.resolve(f"uno:pipe,name={pipe};urp;StarOffice.ComponentContext")
            break
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    desktop = remote.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", remote)
    document = desktop.loadComponentFromURL(pathlib.Path(source).resolve().as_uri(), "_blank", 0, (prop("Hidden", True),))
    if document is None:
        raise RuntimeError("document load failed")
    try:
        if hasattr(document, "calculateAll"):
            document.calculateAll()
        if not filter_name and output.lower().endswith(".pdf"):
            if document.supportsService("com.sun.star.presentation.PresentationDocument"):
                filter_name = "impress_pdf_Export"
            elif document.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
                filter_name = "calc_pdf_Export"
            else:
                filter_name = "writer_pdf_Export"
        options = (prop("Overwrite", True),) + ((prop("FilterName", filter_name),) if filter_name else ())
        if filter_name == "impress_pdf_Export":
            # Slide N must stay page N: the viewer and the slide text count hidden slides too.
            hidden = uno.Any("[]com.sun.star.beans.PropertyValue", (prop("ExportHiddenSlides", True),))
            options += (prop("FilterData", hidden),)
        # FilterData is a typed sequence; only uno.invoke keeps that type across the bridge.
        uno.invoke(
            document, "storeToURL", (pathlib.Path(output).resolve().as_uri(), uno.Any("[]com.sun.star.beans.PropertyValue", options))
        )
    finally:
        document.close(True)


if __name__ == "__main__":
    main()
