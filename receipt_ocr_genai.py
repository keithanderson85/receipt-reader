import re
import logging
import json
import os
import base64
import time
import random
import io
from typing import Dict, List, Optional, Tuple
from datetime import datetime

from receipt_items import merge_photo_items, subtotal_note

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Import OpenAI (used for both OpenRouter and direct OpenAI)
try:
    from openai import (
        OpenAI,
        APIError,
        BadRequestError,
        RateLimitError,
        APITimeoutError,
        APIConnectionError,
        InternalServerError
    )
    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False
    BadRequestError = Exception
    logger.warning("OpenAI SDK not available. Install with: pip install openai")

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "google/gemini-2.5-flash"


def _extract_json_object(text: str) -> Dict:
    """Extract and parse a JSON object from an LLM response, tolerating code fences, trailing commas, and inch quotes."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("Empty response from vision model")

    # Strip markdown code fences if present
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    start_idx = cleaned.find("{")
    end_idx = cleaned.rfind("}") + 1
    candidate = cleaned[start_idx:end_idx] if (start_idx != -1 and end_idx > start_idx) else cleaned

    # Try direct parse first, then progressive gentle repairs
    attempts = [
        candidate,
        # Strip trailing commas before } or ]
        re.sub(r",\s*([}\]])", r"\1", candidate),
    ]
    # Also repair unescaped inch marks like 55" TV or 1/2" DRILL inside string values
    inch_fixed = re.sub(r'(?<=[\d])"(?=\s*[A-Za-z0-9/\-])', ' in', attempts[1])
    attempts.append(inch_fixed)
    # Remove any raw control characters inside strings (newlines/tabs)
    attempts.append(re.sub(r"[\x00-\x1f]+", " ", inch_fixed))

    last_err = None
    for cand in attempts:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
            last_err = ValueError("Vision model returned JSON that is not an object")
        except json.JSONDecodeError as err:
            last_err = err

    raise last_err or ValueError("Invalid JSON from vision model")


def _non_negative_float(val, default: float = 0.0) -> float:
    """Parse a numeric value (accepting strings like '$12.50' or '-5.00') as a non-negative float."""
    if val is None or val == "":
        return default
    try:
        if isinstance(val, str):
            val = val.replace("$", "").replace(",", "").strip()
        num = float(val)
        return round(abs(num), 2)
    except (ValueError, TypeError):
        return default

# Import PDF processing
try:
    from pdf2image import convert_from_path
    from PIL import Image
    PDF_PROCESSING_AVAILABLE = True
except ImportError:
    PDF_PROCESSING_AVAILABLE = False
    logger.warning("PDF processing not available. Install with: pip install pdf2image pillow")

class ReceiptOCRGenAI:
    def __init__(
        self,
        openrouter_api_key: Optional[str] = None,
        openrouter_model: Optional[str] = None,
        openai_api_key: Optional[str] = None,  # deprecated alias for backwards compatibility in tests
    ):
        """Initialize the OpenRouter Vision OCR client."""
        self.provider: Optional[str] = None
        self.default_model: str = DEFAULT_OPENROUTER_MODEL
        self.openai_client = None
        self.json_retry_delay: float = 1.0
        self.configure(
            openrouter_api_key=openrouter_api_key or openai_api_key,
            openrouter_model=openrouter_model,
        )

    def configure(
        self,
        openrouter_api_key: Optional[str] = None,
        openrouter_model: Optional[str] = None,
        openai_api_key: Optional[str] = None,  # ignored if openrouter_api_key is set
    ) -> None:
        """Configure or reconfigure the OpenRouter vision client and model."""
        or_key = (openrouter_api_key or openai_api_key or "").strip()
        or_model = (openrouter_model or os.getenv("OPENROUTER_MODEL") or DEFAULT_OPENROUTER_MODEL).strip()
        self.default_model = or_model

        if not OPENAI_AVAILABLE:
            self.provider = None
            self.openai_client = None
            logger.warning("OpenAI SDK not installed; vision OCR unavailable")
            return

        if or_key:
            self.provider = "openrouter"
            try:
                self.openai_client = OpenAI(
                    api_key=or_key,
                    base_url=OPENROUTER_BASE_URL,
                    timeout=40.0,
                    max_retries=0,  # Handled in call_openai_with_retry with exponential backoff
                    default_headers={
                        "HTTP-Referer": os.getenv("OPENROUTER_SITE_URL", "http://localhost:5000"),
                        "X-Title": "Receipt Reader",
                    },
                )
                logger.info(f"OpenRouter client initialized successfully with model: {self.default_model}")
            except Exception as e:
                logger.error(f"Failed to initialize OpenRouter client: {e}")
                self.openai_client = None
                self.provider = None
            return

        logger.warning("No OpenRouter API key provided")
        self.provider = None
        self.openai_client = None

    def _get_poppler_path(self) -> Optional[str]:
        """Resolve local poppler binary path on Windows if present."""
        if os.name == 'nt':
            current_dir = os.path.dirname(os.path.abspath(__file__))
            local_poppler = os.path.join(current_dir, 'poppler', 'poppler-24.08.0', 'Library', 'bin')
            if os.path.exists(local_poppler):
                return local_poppler
        return None

    def convert_pdf_to_images(self, pdf_path: str) -> Tuple[str, List[str], int]:
        """
        Convert all pages of a PDF to JPEG images.
        Stitches multi-page receipts vertically into a single permanent JPEG.
        Returns: (stitched_image_path, list_of_page_image_paths, page_count)
        """
        if not PDF_PROCESSING_AVAILABLE:
            raise ImportError("PDF processing not available. Install with: pip install pdf2image pillow")
            
        try:
            logger.info(f"Converting PDF to image(s): {pdf_path}")
            poppler_path = self._get_poppler_path()
            
            # Convert all pages from PDF (dpi 150 is optimal for fast OCR and low TPM footprint)
            if poppler_path:
                images = convert_from_path(pdf_path, dpi=150, poppler_path=poppler_path)
            else:
                images = convert_from_path(pdf_path, dpi=150)
            
            page_count = len(images)
            if page_count == 0:
                raise ValueError("No pages found in PDF")

            temp_dir = os.path.dirname(pdf_path)
            base_name = os.path.splitext(os.path.basename(pdf_path))[0]
            stitched_image_path = os.path.join(temp_dir, f"{base_name}.jpg")
            page_image_paths = []

            if page_count == 1:
                # Single page receipt
                images[0].save(stitched_image_path, 'JPEG', quality=92)
                page_image_paths.append(stitched_image_path)
                logger.info(f"PDF (1 page) converted to: {stitched_image_path}")
            else:
                # Multi-page receipt: stitch vertically and save individual page images
                logger.info(f"Multi-page PDF detected ({page_count} pages). Stitching vertically...")
                
                # Save each page individually for high-fidelity multi-image prompt
                for idx, img in enumerate(images):
                    page_path = os.path.join(temp_dir, f"{base_name}_page_{idx+1}.jpg")
                    img.save(page_path, 'JPEG', quality=90)
                    page_image_paths.append(page_path)

                # Create vertical composite
                total_height = sum(img.height for img in images)
                max_width = max(img.width for img in images)
                
                composite = Image.new('RGB', (max_width, total_height), color=(255, 255, 255))
                y_offset = 0
                for img in images:
                    x_offset = (max_width - img.width) // 2
                    composite.paste(img, (x_offset, y_offset))
                    y_offset += img.height

                composite.save(stitched_image_path, 'JPEG', quality=90)
                logger.info(f"Multi-page PDF ({page_count} pages) stitched to: {stitched_image_path}")

            return stitched_image_path, page_image_paths, page_count
            
        except Exception as e:
            logger.error(f"Failed to convert PDF to image: {e}")
            raise

    def stitch_photos(self, photo_paths: List[str], out_path: str, target_width: int = 1400) -> str:
        """Stack several photos of one long receipt into a single JPEG for archiving/display."""
        if not PDF_PROCESSING_AVAILABLE:
            raise ImportError("Image processing not available. Install with: pip install pillow")

        from PIL import ImageOps
        frames = []
        try:
            for path in photo_paths:
                with Image.open(path) as raw:
                    img = ImageOps.exif_transpose(raw).convert('RGB')
                if img.width != target_width:
                    img = img.resize((target_width, max(1, round(img.height * target_width / img.width))))
                frames.append(img)

            composite = Image.new('RGB', (target_width, sum(f.height for f in frames)), (255, 255, 255))
            y = 0
            for f in frames:
                composite.paste(f, (0, y))
                y += f.height
            composite.save(out_path, 'JPEG', quality=85)
            return out_path
        finally:
            for f in frames:
                f.close()

    def convert_pdf_to_image(self, pdf_path: str) -> str:
        """Backward-compatible helper returning single/stitched image path."""
        stitched_path, _, _ = self.convert_pdf_to_images(pdf_path)
        return stitched_path

    def encode_image_to_base64(self, image_path: str) -> str:
        """Encode image to base64 for OpenAI Vision."""
        try:
            if not os.path.exists(image_path):
                raise FileNotFoundError(f"Image file not found: {image_path}")
            
            file_size = os.path.getsize(image_path)
            
            # If image is over 4MB, downscale/compress with PIL
            if file_size > 4 * 1024 * 1024:
                logger.info(f"Image large ({file_size / 1024 / 1024:.1f}MB), compressing...")
                with Image.open(image_path) as img:
                    img.thumbnail((1600, 1600))
                    buffer = io.BytesIO()
                    img.save(buffer, format="JPEG", quality=85)
                    return base64.b64encode(buffer.getvalue()).decode('utf-8')
            
            with open(image_path, "rb") as image_file:
                return base64.b64encode(image_file.read()).decode('utf-8')
        except Exception as e:
            logger.error(f"Failed to encode image {image_path}: {e}")
            raise

    def call_openai_with_retry(
        self,
        messages: List[Dict],
        model: Optional[str] = None,
        max_retries: int = 3,
        max_tokens: int = 4000
    ) -> Optional[str]:
        """Call OpenRouter Vision API with typed exception handling, JSON mode fallback, and exponential backoff."""
        if not self.openai_client:
            raise Exception("Vision API client not initialized. Set OPENROUTER_API_KEY in .env or Settings.")

        use_model = model or self.default_model
        last_error = None
        use_json_mode = True

        for attempt in range(max_retries):
            try:
                logger.info(f"OpenRouter API call (attempt {attempt + 1}/{max_retries}, model: {use_model})...")

                kwargs = dict(
                    model=use_model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=0.1,
                )
                if use_json_mode:
                    kwargs["response_format"] = {"type": "json_object"}

                response = self.openai_client.chat.completions.create(**kwargs)

                choices = getattr(response, "choices", None) or []
                response_text = (choices[0].message.content if choices and choices[0].message else None) or ""
                if not response_text.strip():
                    raise ValueError("Empty response returned by vision model")

                logger.info(f"✅ OpenRouter API successful on attempt {attempt + 1}")
                return response_text

            except BadRequestError as bad_req:
                # Some OpenRouter vision models reject response_format={"type": "json_object"}; retry once without it.
                if use_json_mode and "response_format" in str(bad_req).lower():
                    logger.warning(f"⚠️ Model {use_model} rejected response_format=json_object; retrying without it.")
                    use_json_mode = False
                    continue
                last_error = bad_req
                logger.error(f"❌ Bad request during OpenRouter call: {bad_req}")
                raise bad_req

            except (RateLimitError, APITimeoutError, APIConnectionError, InternalServerError, APIError, ValueError) as retryable_err:
                last_error = retryable_err
                logger.warning(f"⚠️ Retryable OpenRouter error (attempt {attempt + 1}/{max_retries}): {retryable_err}")

                if attempt < max_retries - 1:
                    jitter = random.uniform(0.5, 1.5)
                    wait_time = (2 ** attempt) * 1.5 + jitter
                    if isinstance(retryable_err, RateLimitError):
                        wait_time = max(wait_time, 5.0 * (attempt + 1) + jitter)

                    logger.info(f"⏳ Backing off for {wait_time:.1f}s before retry...")
                    time.sleep(wait_time)
                    continue
                else:
                    raise retryable_err

            except Exception as e:
                last_error = e
                logger.error(f"❌ Non-retryable error during OpenRouter call: {e}")
                raise e

        logger.error(f"All {max_retries} attempts failed. Last error: {last_error}")
        raise last_error

    def create_fallback_result(self, image_path: str, error_message: str) -> Dict:
        """Create a fallback result when the Vision API is unavailable."""
        filename = os.path.basename(image_path)
        
        date_match = re.search(r'(\d{8})', filename)
        receipt_date = None
        if date_match:
            try:
                receipt_date = datetime.strptime(date_match.group(1), '%Y%m%d').date()
            except Exception:
                pass
        
        provider_label = "OpenRouter" if self.provider == "openrouter" else "Vision API"
        return {
            'raw_text': f'Receipt processing temporarily unavailable.\nError: {error_message}\nFilename: {filename}',
            'merchant_name': 'Processing Unavailable',
            'amount': None,
            'receipt_total': 0.0,
            'store_credit_used': 0.0,
            'prior_payments': 0.0,
            'payment_method': '',
            'payment_notes': '',
            'store_number': '',
            'transaction_number': '',
            'date': receipt_date or datetime.now().date(),
            'items': [{
                'description': 'Receipt processing temporarily unavailable due to server issues',
                'price': None,
                'quantity': 1
            }],
            'success': False,
            'error': f'{provider_label} unavailable: {error_message}',
            'method': 'fallback',
            'note': 'Please try again later'
        }

    QUICK_PROMPT = """Read ONLY these three things from this receipt and answer in exact JSON:

{"merchant_name": "store name", "amount": 15.99, "date": "YYYY-MM-DD"}

- amount is Paid Today at the register (the exact card/cash tender paid today: receipt_total - store_credit_used - prior_payments), as a number.
- date is the transaction date.
- If there are several images they are the top and the bottom of ONE receipt: combine them.
- Use null for anything you cannot read. JSON only."""

    @staticmethod
    def parse_receipt_date(value) -> Optional[str]:
        """Best-effort date -> 'YYYY-MM-DD' (None when unreadable)."""
        if not value:
            return None
        text = str(value).split('T')[0].strip()
        for fmt in ('%Y-%m-%d', '%m/%d/%Y', '%m-%d-%Y', '%Y/%m/%d', '%m/%d/%y'):
            try:
                return datetime.strptime(text, fmt).date().isoformat()
            except ValueError:
                continue
        return None

    def quick_read(self, image_paths: List[str]) -> Optional[Dict]:
        """Fast, cheap first pass: just merchant, grand total and date (a few seconds, tiny output).

        Used for the instant duplicate check while the full read (items, tax, ...) carries on in the background.
        Returns None when it can't be read; never raises.
        """
        if not self.openai_client or not image_paths:
            return None
        try:
            content = [{"type": "text", "text": self.QUICK_PROMPT}]
            for path in image_paths:
                ext = os.path.splitext(path)[1].lower()
                mime = "image/png" if ext == '.png' else "image/jpeg"
                content.append({"type": "image_url", "image_url": {
                    "url": f"data:{mime};base64,{self.encode_image_to_base64(path)}", "detail": "high"}})
            raw = self.call_openai_with_retry([{"role": "user", "content": content}],
                                              model=self.default_model, max_retries=2, max_tokens=200)
            data = _extract_json_object(raw)
            try:
                amount = round(float(data.get('amount')), 2)
            except (TypeError, ValueError):
                amount = None
            return {
                'merchant_name': (data.get('merchant_name') or '').strip() or None,
                'amount': amount,
                'date': self.parse_receipt_date(data.get('date')),
            }
        except Exception as exc:
            logger.warning("Quick read failed: %s", exc)
            return None

    def process_receipt(self, image_path: str, photo_paths: Optional[List[str]] = None) -> Dict:
        """Main method to process a receipt image/PDF using OpenAI Vision API.

        ``photo_paths`` (2+ images, in order) are treated as consecutive photos of ONE
        long receipt: they are read together, stitched into a single image, and repeated
        lines from overlapping/duplicated photos are merged.
        """
        logger.info(f"Processing receipt: {image_path}")

        if not self.openai_client:
            error_msg = "OpenAI client not initialized. Please provide a valid API key."
            logger.error(error_msg)
            return self.create_fallback_result(image_path, error_msg)

        converted_image_path = None
        page_image_paths = []
        is_pdf = False
        is_multi_photo = bool(photo_paths and len(photo_paths) > 1)
        page_count = 1

        try:
            file_ext = os.path.splitext(image_path)[1].lower()
            if is_multi_photo:
                page_image_paths = list(photo_paths)
                page_count = len(page_image_paths)
                stitched_path = os.path.splitext(page_image_paths[0])[0] + '_receipt.jpg'
                converted_image_path = self.stitch_photos(page_image_paths, stitched_path)
                logger.info(f"{page_count} photos stitched to: {converted_image_path}")
            elif file_ext == '.pdf':
                logger.info("PDF file detected, converting pages to image(s)...")
                is_pdf = True
                converted_image_path, page_image_paths, page_count = self.convert_pdf_to_images(image_path)
                logger.info(f"PDF converted: {page_count} page(s). Stitched: {converted_image_path}")
            else:
                converted_image_path = image_path
                page_image_paths = [image_path]

            # Build image_url content items for OpenAI message
            image_content_items = []
            
            # If multi-page PDF (<= 5 pages), send each page image individually for maximum OCR resolution
            if is_multi_photo:
                send_individually = page_count <= 8
            else:
                send_individually = is_pdf and 1 < page_count <= 5
            images_to_send = page_image_paths if send_individually else [converted_image_path]
            
            for img_p in images_to_send:
                base64_img = self.encode_image_to_base64(img_p)
                ext = os.path.splitext(img_p)[1].lower()
                mime = "image/png" if ext == '.png' else "image/jpeg"
                image_content_items.append({
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime};base64,{base64_img}",
                        "detail": "high"
                    }
                })

            prompt_instructions = """Analyze this receipt image (which may have one or multiple pages/parts) and extract all financial, payment, store, and item details in exact JSON format:

{
    "merchant_name": "name of the business/store",
    "address": "full street address of the store (e.g. '123 Main St, Reno, NV 89501')",
    "location": "city and state of the store (e.g. 'Reno, NV' or 'Sparks, NV')",
    "store_number": "numeric store code that appears on bank statements (e.g. '2027' or '14205'), or ''",
    "transaction_number": "receipt Transaction: or Trans# ID (e.g. '2292856569' or '1115977399'), or ''",
    "date": "YYYY-MM-DD",
    "items": [
        {
            "description": "item description",
            "price": 5.00,
            "quantity": 1,
            "sku": "item code/sku if visible, or null",
            "discount": 0
        }
    ],
    "subtotal": 204.00,
    "tax_amount": 16.86,
    "tax_rate": 8.25,
    "discount_amount": 0,
    "extra_discount": 0,
    "receipt_total": 220.86,
    "store_credit_used": 0,
    "prior_payments": 20.40,
    "amount": 200.46,
    "payment_method": "card",
    "payment_notes": "LAYAWAY REDEEM · Total $220.86 · Prev. Paymnts $20.40 · VISA/MC $200.46"
}

Important extraction rules:
1. Extract ALL line items across all visible pages/sections in sequential order.
2. If quantity is specified (e.g. "3 @ $2.50" or "2 x $5.00"), set quantity and per-unit price correctly.
3. If an item line begins with a count (e.g. "6 Men's Shoes"), set quantity=6.
4. subtotal is merchandise subtotal BEFORE tax.
5. tax_amount is sales tax ("Tax" or "Tax/Shipping"; 0 for tax-exempt/thrift).
6. discount_amount is coupons/markdowns (positive number, 0 if none). Do NOT lump store credit or prior payments here.
7. receipt_total is the gross receipt Total BEFORE store credits or prior payments (Subtotal + Tax - Discount).
8. store_credit_used is rewards points, store credit, or trade-in credit applied (positive number, 0 if none).
9. prior_payments is earlier layaway deposits / previous payments ("Prev. Paymnts"; positive number, 0 if none).
10. amount MUST be Paid Today at the register — the exact card or cash tender paid today:
    amount = receipt_total - store_credit_used - prior_payments
11. payment_method MUST be one of: "card", "cash", "mixed", or "other".

Format A — Cash America / Super Pawn receipts:
- Header shows store number like "Cash America #2027" -> set store_number = "2027".
- Top-right shows receipt type (e.g. "LAYAWAY REDEEM", "LAYAWAY PAYMENT", "SALE") and "Transaction: 2292856569" -> store ID in transaction_number.
- Bottom-right math block:
  - "Subtotal" -> subtotal
  - "Tax" -> tax_amount
  - "Total" -> receipt_total
  - "Prev. Paymnts" -> prior_payments
  - "VISA/MC" (or "Debit" / "Credit") -> amount and payment_method = "card". Only set payment_method = "cash" if paid by actual cash tender (do NOT confuse "Change: Cash .00" with cash payment). If both card and cash tender are paid, set "mixed".
  - Build payment_notes concisely, e.g. "LAYAWAY REDEEM · Total $220.86 · Prev. Paymnts $20.40 · VISA/MC $200.46".

Format B — Metro Pawn / EZPAWN receipts:
- Header shows "Metro Pawn #E0205" or "EZPAWN #E0114".
- IMPORTANT store_number rule: Look at the 12-digit item SKU numbers on the receipt (e.g. "142059168306", "142059164256") — the FIRST 5 DIGITS ("14205") are the exact store number printed on bank statements ("METRO PAWN 14205"). Extract that 5-digit prefix into store_number when present!
- "Trans#: 1115977399" -> transaction_number.
- "Transaction(s) Summary" at the bottom:
  - "Subtotal" -> subtotal
  - "Tax/Shipping" -> tax_amount
  - "Total" -> receipt_total
  - "Tender Type: Rewards credit Inflow" -> store_credit_used
  - "Tender Type: Credit Card Inflow" (or Debit Card Inflow) -> amount and payment_method = "card" (if "Cash Inflow", set "cash"; if both card and cash inflow, set "mixed").
  - Build payment_notes concisely, e.g. "Total $873.70 · Rewards credit $16.00 · Credit Card $857.70".

12. Escape any double quotes inside item descriptions (or write "in" instead of " for inches, e.g. "55 in TV"). Return valid JSON only."""

            if is_multi_photo and send_individually:
                prompt_instructions += f"""

MULTI-PHOTO RECEIPT: the {len(images_to_send)} images are consecutive photos, in order, of ONE long receipt. Neighbouring photos often overlap, and the same photo may even be included twice.
- For EVERY item, add a "photo" field with the 1-based number of the image you read it from.
- List every item you can read in each image, even when its line also appears in the previous image. Do NOT merge or skip repeated lines yourself - the application removes overlaps.
- Take merchant, address, date, subtotal, tax and total from the receipt's header/totals only; never add them up across photos."""

            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_instructions},
                        *image_content_items
                    ]
                }
            ]

            logger.info(f"Sending vision request ({len(image_content_items)} image(s), {page_count} page(s))...")

            parsed_data = None
            response_text = ""
            last_parse_error = None
            max_json_attempts = 2

            for json_attempt in range(max_json_attempts):
                attempt_messages = messages
                if json_attempt > 0:
                    retry_prompt = (
                        prompt_instructions
                        + "\n\nCRITICAL: Your previous response was not valid JSON. "
                          "Return ONLY one complete, valid JSON object matching the schema above, "
                          "with no markdown fences, no commentary, and NO unescaped double quotes inside strings."
                    )
                    attempt_messages = [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": retry_prompt},
                                *image_content_items,
                            ],
                        }
                    ]

                raw_response = self.call_openai_with_retry(
                    attempt_messages,
                    model=self.default_model,
                    max_retries=2,
                    max_tokens=4000,
                )
                response_text = (raw_response or "").strip()
                logger.info(f"Raw response preview (attempt {json_attempt + 1}): {response_text[:300]}...")

                try:
                    parsed_data = _extract_json_object(response_text)
                    break
                except (json.JSONDecodeError, ValueError) as e:
                    last_parse_error = e
                    logger.warning(
                        f"⚠️ JSON parsing failed on attempt {json_attempt + 1}/{max_json_attempts}: {e}"
                    )
                    if json_attempt < max_json_attempts - 1 and self.json_retry_delay > 0:
                        time.sleep(self.json_retry_delay * (json_attempt + 1))

            if parsed_data is None:
                logger.error(f"Failed to parse JSON after {max_json_attempts} attempts: {last_parse_error}")
                return self.create_fallback_result(image_path, f"JSON parsing failed: {str(last_parse_error)}")

            # Process items list
            items_list = parsed_data.get('items', []) or []
            photo_notes = []
            if is_multi_photo:
                items_list, photo_notes = merge_photo_items(items_list, page_count)
                photo_notes += subtotal_note(items_list, parsed_data.get('subtotal'))
            if (
                items_list
                and len(items_list) == 1
                and items_list[0].get('quantity', 1) == 1
                and parsed_data.get('subtotal')
            ):
                try:
                    price = float(items_list[0].get('price'))
                    subtotal_val = float(parsed_data.get('subtotal'))
                    qty_guess = round(subtotal_val / price)
                    if qty_guess > 1 and abs((price * qty_guess) - subtotal_val) < 0.02:
                        items_list[0]['quantity'] = qty_guess
                except Exception:
                    pass

            item_level_discount = 0.0
            for it in items_list:
                try:
                    item_level_discount += float(it.get('discount', 0) or 0)
                except (ValueError, TypeError):
                    pass

            extra_discount_val = float(parsed_data.get('extra_discount', 0) or 0)
            item_level_discount += extra_discount_val

            store_credit_used = _non_negative_float(parsed_data.get('store_credit_used'), 0.0)
            prior_payments = _non_negative_float(parsed_data.get('prior_payments'), 0.0)
            subtotal_val = _non_negative_float(parsed_data.get('subtotal'), None)
            tax_val = _non_negative_float(parsed_data.get('tax_amount'), 0.0)
            discount_val = _non_negative_float(parsed_data.get('discount_amount'), 0.0) or round(item_level_discount, 2)
            receipt_total_val = _non_negative_float(parsed_data.get('receipt_total'), None)
            amount_val = _non_negative_float(parsed_data.get('amount'), None)

            raw_payment_notes = parsed_data.get('payment_notes')
            payment_notes = str(raw_payment_notes).strip() if raw_payment_notes else ''
            if payment_notes.lower() in ('null', 'none', 'n/a'):
                payment_notes = ''

            # Normalize payment_method to card / cash / mixed / other / ""
            raw_pm = str(parsed_data.get('payment_method') or '').strip().lower()
            if raw_pm in ('card', 'cash', 'mixed', 'other'):
                payment_method = raw_pm
            elif any(w in raw_pm for w in ('visa', 'mc', 'master', 'debit', 'credit', 'amex', 'discover', 'card')):
                payment_method = 'card'
            elif 'cash' in raw_pm:
                payment_method = 'cash'
            elif 'mix' in raw_pm or 'split' in raw_pm:
                payment_method = 'mixed'
            elif raw_pm and raw_pm not in ('null', 'none', 'n/a'):
                payment_method = 'other'
            else:
                payment_method = ''

            # Extract / normalize store_number & transaction_number
            raw_store_num = str(parsed_data.get('store_number') or '').strip().lstrip('#')
            if raw_store_num.lower() in ('null', 'none', 'n/a'):
                raw_store_num = ''
            raw_trans_num = str(parsed_data.get('transaction_number') or '').strip().lstrip('#')
            if raw_trans_num.lower() in ('null', 'none', 'n/a'):
                raw_trans_num = ''

            merchant_raw = str(parsed_data.get('merchant_name') or '').strip()
            merchant_low = merchant_raw.lower()

            # Format B deterministic rule: Metro Pawn / EZPAWN 12-digit SKU prefix -> 5-digit bank-statement store_number
            if any(k in merchant_low for k in ('metro pawn', 'ezpawn', 'ez pawn')):
                for it in items_list:
                    sku_digits = re.sub(r'\D', '', str(it.get('sku') or ''))
                    if len(sku_digits) == 12:
                        raw_store_num = sku_digits[:5]
                        break
            elif not raw_store_num:
                # Format A deterministic fallback: Cash America / Super Pawn "#2027" or SKU "2027-..."
                m_hash = re.search(r'#\s*(\d{3,6})\b', merchant_raw)
                if m_hash:
                    raw_store_num = m_hash.group(1)
                else:
                    for it in items_list:
                        m_sku = re.match(r'^(\d{3,6})-', str(it.get('sku') or '').strip())
                        if m_sku:
                            raw_store_num = m_sku.group(1)
                            break

            # Compute receipt_total if omitted
            if receipt_total_val is None or (receipt_total_val == 0 and subtotal_val):
                if subtotal_val is not None:
                    receipt_total_val = round(max(0.0, subtotal_val + tax_val - discount_val), 2)
                elif amount_val is not None:
                    receipt_total_val = round(amount_val + store_credit_used + prior_payments, 2)
                else:
                    receipt_total_val = 0.0

            # Validation rule: verify abs((receipt_total - store_credit_used - prior_payments) - amount) <= 0.05
            if receipt_total_val > 0 and amount_val is not None:
                expected_paid_today = round(max(0.0, receipt_total_val - store_credit_used - prior_payments), 2)
                if abs(expected_paid_today - amount_val) > 0.05:
                    # If model returned gross receipt_total as amount despite credits/prior_payments, correct amount to Paid Today
                    if (store_credit_used > 0 or prior_payments > 0) and abs(amount_val - receipt_total_val) <= 0.05:
                        logger.info(
                            f"Adjusting amount from gross total {amount_val} to Paid Today {expected_paid_today} "
                            f"(credit={store_credit_used}, prior={prior_payments})"
                        )
                        amount_val = expected_paid_today
                    else:
                        logger.warning(
                            f"Receipt math check mismatch: receipt_total({receipt_total_val}) - "
                            f"credit({store_credit_used}) - prior({prior_payments}) = {expected_paid_today} "
                            f"vs amount({amount_val})"
                        )
            elif receipt_total_val > 0 and amount_val is None:
                amount_val = round(max(0.0, receipt_total_val - store_credit_used - prior_payments), 2)

            method_prefix = "openrouter_vision" if self.provider == "openrouter" else "gpt_vision"

            result = {
                'raw_text': response_text,
                'merchant_name': merchant_raw,
                'address': parsed_data.get('address', ''),
                'location': parsed_data.get('location', ''),
                'store_number': raw_store_num,
                'transaction_number': raw_trans_num,
                'amount': amount_val,
                'receipt_total': receipt_total_val,
                'date': parsed_data.get('date'),
                'items': items_list,
                'tax_amount': tax_val,
                'tax_rate': parsed_data.get('tax_rate'),
                'discount_amount': discount_val,
                'store_credit_used': store_credit_used,
                'prior_payments': prior_payments,
                'payment_method': payment_method,
                'payment_notes': payment_notes,
                'subtotal': subtotal_val if subtotal_val is not None else 0.0,
                'page_count': page_count,
                'is_multipage': page_count > 1,
                'photo_notes': photo_notes,
                'success': True,
                'method': f"{method_prefix}_{'pdf_' if is_pdf else 'photos_' if is_multi_photo else ''}{page_count}p",
                'original_filename': os.path.basename(image_path) if is_pdf else None,
                'converted_filename': os.path.basename(converted_image_path) if (is_pdf or is_multi_photo) else None
            }

            # Convert date string to date object
            if result['date']:
                try:
                    result['date'] = datetime.strptime(str(result['date']).split('T')[0], '%Y-%m-%d').date()
                except ValueError:
                    for fmt in ['%m/%d/%Y', '%d/%m/%Y', '%Y/%m/%d']:
                        try:
                            result['date'] = datetime.strptime(str(result['date']), fmt).date()
                            break
                        except ValueError:
                            continue
                    else:
                        result['date'] = datetime.now().date()

            # Clean up original PDF if converted
            if (is_pdf or is_multi_photo) and converted_image_path:
                try:
                    if os.path.exists(image_path) and image_path != converted_image_path:
                        os.remove(image_path)
                        logger.info(f"Cleaned up original PDF: {image_path}")
                except OSError as e:
                    logger.warning(f"Could not remove PDF file {image_path}: {e}")
                
                # Clean up individual page temp files if more than 1
                for p_img in page_image_paths:
                    if p_img != converted_image_path and os.path.exists(p_img):
                        try:
                            os.remove(p_img)
                        except OSError:
                            pass

                result['processed_filename'] = os.path.basename(converted_image_path)

            if (result['discount_amount'] in [None, 0]) and item_level_discount > 0:
                result['discount_amount'] = item_level_discount

            if result['discount_amount'] and result['discount_amount'] < 0:
                result['discount_amount'] = abs(result['discount_amount'])

            if not result['discount_amount']:
                coupon_match = re.search(r'(?i)(coupon|discount|savings)[^\d]*(?:-|\$)(\d+\.\d{2})', response_text)
                if coupon_match:
                    try:
                        result['discount_amount'] = float(coupon_match.group(2))
                    except ValueError:
                        pass

            if (result.get('subtotal') is not None) and (result.get('receipt_total') is not None) and result['receipt_total'] > 0:
                try:
                    derived_discount = (
                        float(result['subtotal'])
                        + float(result['tax_amount'] or 0)
                    ) - float(result['receipt_total'])
                    if derived_discount > float(result['discount_amount'] or 0) + 0.009:
                        result['discount_amount'] = round(derived_discount, 2)
                except Exception:
                    pass

            logger.info(f"Processing complete for {image_path}. Pages: {page_count}. Success: {result['success']}")
            return result

        except Exception as e:
            logger.error(f"Error processing receipt: {e}")
            import traceback
            traceback.print_exc()
            
            if converted_image_path and converted_image_path != image_path and os.path.exists(converted_image_path):
                try:
                    os.remove(converted_image_path)
                except OSError:
                    pass
            
            return self.create_fallback_result(image_path, str(e)) 